"""Open WebUI acceptance checks: pure evaluators over data acceptance.py collected from Kind.

No I/O here. Verdict details carry ids, counts and states, never chat text, passwords or tokens.
Owner: docs/openwebui-dev.md (acceptance lane), ADR-0007 conditions.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field

DOCS_FUNCTION = "mainframe_rag_docs"
DOCS_MODELS = sorted(f"{DOCS_FUNCTION}.{entry}" for entry in ("standard", "quick", "thorough"))
DOCS_DEFAULT = f"{DOCS_FUNCTION}.standard"  # the chart's DEFAULT_MODELS
# restricted-v2 assigns UIDs from the namespace range; Kind stand-ins use this one.
UID_RANGE_START = 1000700000
# The only names an Open WebUI pod may resolve (plus search-domain expansions); anything else is egress.
ALLOWED_DNS_BASES = ("dex.localhost", "rag-agent")


@dataclass
class Verdict:
    name: str
    ok: bool
    detail: dict = field(default_factory=dict)

    def as_json(self) -> dict:
        return {"check": self.name, "ok": self.ok, **self.detail}


def _v(name: str, ok: bool, **detail) -> Verdict:
    return Verdict(name, bool(ok), detail)


def check_uid(id_output: str, expected_uid: int, image_uid: int) -> Verdict:
    """`id -u; id -g` output of the running container: the namespace's UID in group 0."""
    parts = id_output.split()
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        return _v("uid", False, reason="unparseable id output")
    uid, gid = int(parts[0]), int(parts[1])
    ok = uid == expected_uid and uid >= UID_RANGE_START and uid != image_uid and gid == 0
    return _v("uid", ok, uid=uid, gid=gid, expected_uid=expected_uid, image_uid=image_uid)


def check_pod_security(pod: dict) -> Verdict:
    """The Pod Security 'restricted' shape of the rendered pod, every container."""
    spec = pod.get("spec", {})
    psc = spec.get("securityContext", {})
    problems: list[str] = []
    if psc.get("runAsNonRoot") is not True:
        problems.append("pod runAsNonRoot is not true")
    if int(psc.get("runAsUser", 0)) < UID_RANGE_START:
        problems.append("pod runAsUser outside the namespace range")
    if (psc.get("seccompProfile") or {}).get("type") not in ("RuntimeDefault", "Localhost"):
        problems.append("no seccomp profile")
    if spec.get("hostNetwork") or spec.get("hostPID") or spec.get("hostIPC"):
        problems.append("host namespaces shared")
    names = []
    for c in spec.get("containers", []):
        names.append(c["name"])
        sc = c.get("securityContext", {})
        if sc.get("allowPrivilegeEscalation") is not False:
            problems.append(f"{c['name']}: privilege escalation allowed")
        if sc.get("privileged"):
            problems.append(f"{c['name']}: privileged")
        if "ALL" not in (sc.get("capabilities") or {}).get("drop", []):
            problems.append(f"{c['name']}: capabilities not dropped")
        if sc.get("readOnlyRootFilesystem") is not True:
            problems.append(f"{c['name']}: root filesystem writable")
    return _v("pod-security", not problems and bool(names), containers=sorted(names), problems=problems)


def check_egress_probes(reachable_rc: int, blocked_rc: int) -> Verdict:
    """Exit codes of scripts/ci/egress_probe.py run inside the pod (0 = expectation met)."""
    return _v("egress-probes", reachable_rc == 0 and blocked_rc == 0,
              allowed_targets_reachable=reachable_rc == 0, other_targets_blocked=blocked_rc == 0)


_DNS_LINE = re.compile(r"\] (\d+\.\d+\.\d+\.\d+):\d+ - \d+ \"(\w+) IN (\S+)")


def dns_names(log_lines: list[str], pod_ips: set[str]) -> set[str]:
    """Names the given pod IPs asked CoreDNS for (query log lines of the `log` plugin)."""
    names: set[str] = set()
    for line in log_lines:
        match = _DNS_LINE.search(line)
        if match and match.group(1) in pod_ips:
            names.add(match.group(3).rstrip(".").lower())
    return names


def count_queries(log_lines: list[str], pod_ips: set[str]) -> int:
    return sum(1 for line in log_lines if (m := _DNS_LINE.search(line)) and m.group(1) in pod_ips)


def allowed_dns_names(search_domains: list[str]) -> set[str]:
    """The IdP and agent names as the pod's resolver asks for them: bare, then with each search domain."""
    return {base if not d else f"{base}.{d}" for base in ALLOWED_DNS_BASES for d in ["", *search_domains]}


def parse_search_domains(resolv_conf: str) -> list[str]:
    for line in resolv_conf.splitlines():
        parts = line.split()
        if parts and parts[0] == "search":
            return [p.strip(".").lower() for p in parts[1:]]
    return []


def check_dns(names: set[str], queries_seen: int, search_domains: list[str]) -> Verdict:
    """Every name resolved by the Open WebUI pod is the IdP or the agent Service, exactly, bare or with one of
    the pod's own search domains appended (not a substring: dex.localhost.attacker.example is stray)."""
    allowed = allowed_dns_names(search_domains)
    stray = sorted(n for n in names if n not in allowed)
    # No query at all (or no resolver search line read) means the log or the pod was wrong, not zero egress.
    return _v("dns-egress", queries_seen > 0 and bool(search_domains) and not stray, distinct_names=len(names),
              queries=queries_seen, search_domains=len(search_domains), stray_names=stray)


def _selects(selector: dict, labels: dict) -> bool:
    for k, v in (selector.get("matchLabels") or {}).items():
        if labels.get(k) != v:
            return False
    for e in selector.get("matchExpressions") or []:
        key, op, values = e.get("key"), e.get("operator"), e.get("values") or []
        have = key in labels
        if op == "In" and not (have and labels[key] in values):
            return False
        if op == "NotIn" and have and labels[key] in values:
            return False
        if op == "Exists" and not have:
            return False
        if op == "DoesNotExist" and have:
            return False
    return True


def check_policies_selecting(pod_labels: dict, policies: list[dict], chart_policy: str = "rag-openwebui") -> Verdict:
    """Names of the NetworkPolicies that govern the pod's egress: exactly the chart's, nothing else."""
    egress = sorted(p["metadata"]["name"] for p in policies
                    if "Egress" in (p.get("spec", {}).get("policyTypes") or [])
                    and _selects(p["spec"].get("podSelector") or {}, pod_labels))
    return _v("egress-policy-owner", egress == [chart_policy], egress_policies=egress)


def check_data_dir(report: dict) -> Verdict:
    """inspect_data.py's report after use: no vector store, no upload, no retrieval rows."""
    vector = report.get("vector_store_paths", [])
    uploads = report.get("uploads", 0)
    vectorish = {t: n for t, n in report.get("vector_like_tables", {}).items() if n}
    rows = {t: n for t, n in report.get("retrieval_content_rows", {}).items() if n}
    has_db = any(f[0] == "webui.db" for f in report.get("data_dir_files", []))
    ok = has_db and not vector and uploads == 0 and not vectorish and not rows
    return _v("data-dir", ok, files=len(report.get("data_dir_files", [])), vector_store_paths=vector,
              uploads=uploads, vector_like_rows=vectorish, retrieval_content_rows=rows, has_db=has_db)


def check_models(users: dict[str, list[str]]) -> Verdict:
    """Each signed-in user sees exactly the Rosetta models (the docs Pipe's entries)."""
    bad = {u: m for u, m in users.items() if sorted(m) != DOCS_MODELS}
    return _v("docs-model-only", bool(users) and not bad, users=sorted(users), unexpected=bad)


def check_revoked_user(signed_in: bool, token_issued: bool) -> Verdict:
    """A user the IdP authenticates but whose only role value is in neither list gets no session."""
    return _v("role-revocation", not signed_in and not token_issued, signed_in=signed_in, token_issued=token_issued)


def check_groups(user_groups: dict[str, list[str]], expected: dict[str, str]) -> Verdict:
    """The IdP group claim is mapped to the Open WebUI group (per user)."""
    missing = {u: g for u, g in expected.items() if g not in user_groups.get(u, [])}
    return _v("group-claim", not missing, missing=missing)


TIMING_KEYS = ("path", "reply", "headers_s", "first_content_s", "last_content_s", "end_s", "max_gap_s",
               "saved_content_s", "done_s")


def check_answer(chat: dict, name: str = "answer-citations") -> Verdict:
    """One saved turn: finished, non-empty, with source events (citations as source chips).
    The client's timings (seconds) ride along for the release record."""
    ok = (bool(chat.get("done")) and chat.get("content_chars", 0) > 0 and chat.get("source_chips", 0) > 0
          and chat.get("source_documents", 0) > 0)
    return _v(name, ok, done=bool(chat.get("done")), content_chars=chat.get("content_chars", 0),
              status_events=chat.get("status_events", 0), source_chips=chat.get("source_chips", 0),
              source_documents=chat.get("source_documents", 0),
              **{k: chat[k] for k in TIMING_KEYS if k in chat})


def check_legacy_chat(listed: list[str], default_models: str | None, turn: dict) -> Verdict:
    """A pre-manifold chat names the bare Function id; v0.13.4 then selects the configured default.
    Pass: the bare id is unlisted, the configured default is DOCS_DEFAULT and listed, and a turn on
    that chat completes with sources.
    Open WebUI rewrites the stored model list on the turn, so the list read afterwards does not decide."""
    default_ok = default_models == DOCS_DEFAULT and DOCS_DEFAULT in listed
    turn_ok = (turn.get("completion_status") == 200 and turn.get("chat_models_created") == [DOCS_FUNCTION]
               and turn.get("model") == DOCS_DEFAULT and check_answer(turn).ok)
    ok = DOCS_FUNCTION not in listed and default_ok and turn_ok
    return _v("legacy-chat-answers", ok, bare_id_listed=DOCS_FUNCTION in listed, default_ok=default_ok,
              turn_ok=turn_ok, done=bool(turn.get("done")), source_chips=turn.get("source_chips", 0),
              models_created=turn.get("chat_models_created"), models_after=turn.get("chat_models"))


# Largest default idle limit a hop falls back to if its setting is lost (nginx proxy_read_timeout;
# OpenShift router 30 s, httpx 5 s). The paced stand-in must stay silent well past it.
DEFAULT_IDLE_S = 60
# Headroom for retrieval and prompt building, so the stand-in does not test the deadline instead.
DEADLINE_MARGIN_S = 20


def check_paced_config(state: dict, deadline_s: float) -> Verdict:
    """Stand-in settings (mock /healthz): first token after 2x DEFAULT_IDLE_S, a stream of at least
    DEFAULT_IDLE_S, and the whole paced answer inside the deadline minus DEADLINE_MARGIN_S."""
    ttft_s = float(state.get("paced_ttft_ms") or 0) / 1000
    stream_s = float(state.get("paced_stream_ms") or 0) / 1000
    ok = (bool(state.get("paced_marker")) and ttft_s >= 2 * DEFAULT_IDLE_S and stream_s >= DEFAULT_IDLE_S
          and deadline_s > 0 and ttft_s + stream_s + DEADLINE_MARGIN_S <= deadline_s)
    return _v("paced-stand-in", ok, marker_set=bool(state.get("paced_marker")), ttft_s=ttft_s,
              stream_s=stream_s, agent_deadline_s=deadline_s)


def check_paced_chat(result: dict, ttft_s: float, stream_s: float) -> Verdict:
    """One paced answer through the full path (router, proxy, Open WebUI, Pipe, agent, gateway):
    complete, cited, and timed so the slow first token and long stream really happened.
    Paths: ui-task (saved message), api-chat (saved message + request timing), api-stream (SSE)."""
    path, total = result.get("path"), ttft_s + stream_s

    def at_least(key: str, bound: float) -> bool:
        value = result.get(key)
        return isinstance(value, (int, float)) and value >= bound

    ok = result.get("completion_status") == 200 and ttft_s > 0
    if path == "ui-task":
        ok = ok and check_answer(result).ok and at_least("saved_content_s", ttft_s) and at_least("done_s", total)
    elif path == "api-chat":
        ok = ok and check_answer(result).ok and at_least("max_gap_s", ttft_s) and at_least("end_s", total)
    elif path == "api-stream":
        ok = (ok and result.get("content_chars", 0) > 0 and result.get("cited_lines", 0) > 0
              and result.get("finish") == "stop" and result.get("done_frame") is True
              and at_least("first_content_s", ttft_s) and at_least("max_gap_s", ttft_s)
              and at_least("last_content_s", total))
    else:
        ok = False
    keep = (*TIMING_KEYS, "completion_status", "done", "content_chars", "source_chips", "source_documents",
            "cited_lines", "finish", "done_frame")
    return _v(f"paced-{path}", ok, ttft_s=ttft_s, stream_s=stream_s, **{k: result[k] for k in keep if k in result})


# ------------------------------------------------------------------ stream-first turns, paced
# The stream contract's numbers and words (docs/agent.md, ADR-0017 D6), stated here on purpose
# and not imported: the lane measures the product against the contract.
KEEPALIVE_INTERVAL_S = 15.0
GAP_SLACK_S = 5.0
# The response starts before any remote call; the bound allows a loaded runner.
HEADERS_BOUND_S = 2.0
# The stage's budget has no operator key (docs/deploy.md, tool-directed research).
TOOL_STAGE_BUDGET_S = 20.0
# The lane's tool-research turn: the first retrieval, the read of the dataset its question
# names, a planning call that asks for a search, that search, then the answer. What ends the
# stage is the corpus's to decide and the final frame's to state: a search that added
# excerpts is followed by the planning call that says done; one that found nothing new ends
# the stage itself (the agent's rule), with no further planning call. With a search the
# stand-in fails, the turn ends inside it.
TOOL_STEPS_BY_STOP = {
    "model_done": ("search", "read", "planning", "search", "planning", "answering"),
    "no_new_hits": ("search", "read", "planning", "search", "answering"),
}
TOOL_TURN_STEPS = TOOL_STEPS_BY_STOP["model_done"]
TOOL_FAILED_STEPS = ("search", "read", "planning", "search")
PLANNING_CALLS = max(steps.count("planning") for steps in TOOL_STEPS_BY_STOP.values())
TOOL_RESEARCH_MODEL = f"{DOCS_FUNCTION}.tool_research"
TOOL_RESEARCH_TOOLS = ("dataset_read", "manuals_search")
TOOL_STOP_REASONS = tuple(TOOL_STEPS_BY_STOP)
# A search that fails after the response started: the HTTP error's code and message in a frame.
STREAM_FAILURE = {"code": "upstream_error", "message": "retrieval failed"}
# The docs Pipe's texts for the above (docs_pipe.py; a test pins these copies).
PIPE_STEP = "Step {step}: {text}"
PIPE_STEP_TEXTS = {
    ("search", "started"): "Searching the documentation\N{HORIZONTAL ELLIPSIS}",
    ("search", "done"): "Searched the documentation",
    ("read", "started"): "Reading a live source\N{HORIZONTAL ELLIPSIS}",
    ("read", "done"): "Live read finished",
    ("planning", "started"): "Planning the next step\N{HORIZONTAL ELLIPSIS}",
    ("planning", "done"): "Planned the next step",
    ("answering", "started"): "Writing the answer\N{HORIZONTAL ELLIPSIS}",
}
PIPE_FAILED = "Request failed"
PIPE_FAILURE_TEXT = "The documentation service could not complete this request. Retry in a moment."
# A saved chat is polled every 3 s; the steps must all be on show long before the first token.
OWUI_STEPS_SHOWN_S = 60.0


def _num(source: dict, key: str) -> float | None:
    value = source.get(key)
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _within(source: dict, key: str, bound: float) -> bool:
    value = _num(source, key)
    return value is not None and value <= bound


def _timeline(turn: dict) -> dict:
    """The evidence of one stream: times and counts only."""
    keys = ("mode", "status", "error", "headers_s", "max_gap_s", "max_gap_to_token_s", "first_content_s",
            "first_token_s", "last_content_s", "end_s", "writes", "keepalives_before_token",
            "keepalives_after_token")
    return {key: turn[key] for key in keys if key in turn}


def check_paced_planner(state: dict, deadline_s: float) -> Verdict:
    """Stand-in planning settings (mock /healthz): a planning call long enough to tell its
    started frame from its done frame, the stage's planning calls within half the stage
    budget so the search and the read are made, and the stage plus the whole paced answer
    inside the deadline minus DEADLINE_MARGIN_S."""
    plan_s = float(state.get("paced_plan_ms") or 0) / 1000
    answer_s = (float(state.get("paced_ttft_ms") or 0) + float(state.get("paced_stream_ms") or 0)) / 1000
    stage_s = PLANNING_CALLS * plan_s
    ok = (plan_s >= 1.0 and stage_s <= TOOL_STAGE_BUDGET_S / 2 and bool(state.get("paced_fault_marker"))
          and deadline_s > 0 and stage_s + answer_s + DEADLINE_MARGIN_S <= deadline_s)
    return _v("paced-planner", ok, plan_s=plan_s, planning_calls=PLANNING_CALLS,
              fault_marker_set=bool(state.get("paced_fault_marker")), agent_deadline_s=deadline_s)


def check_stream_start(label: str, turn: dict) -> Verdict:
    """The response starts at once: status 200 and headers within HEADERS_BOUND_S of the request,
    whatever the turn then waits for."""
    ok = turn.get("status") == 200 and _within(turn, "headers_s", HEADERS_BOUND_S)
    return _v(f"paced-{label}-start", ok, bound_s=HEADERS_BOUND_S, **_timeline(turn))


def check_stream_silence(label: str, turn: dict, ttft_s: float) -> Verdict:
    """No silence longer than the keepalive interval plus slack, on the client's side of the
    socket, from the headers to the first model token (the agent's ledger before it is not
    one). The model's own silence really happened (first token no sooner than the stand-in's
    wait), comments filled it (one per interval, less one for where the wait began) and
    stopped at the first model token: from there the answer's own writes are the traffic."""
    bound = KEEPALIVE_INTERVAL_S + GAP_SLACK_S
    token = _num(turn, "first_token_s")
    ok = ("error" not in turn and ttft_s > 0
          and _within(turn, "max_gap_to_token_s", bound)
          and token is not None and token >= ttft_s
          and (_num(turn, "keepalives_before_token") or 0) >= ttft_s // KEEPALIVE_INTERVAL_S - 1
          and turn.get("keepalives_after_token") == 0 and turn.get("other_comments") == 0)
    return _v(f"paced-{label}-silence", ok, bound_s=bound, ttft_s=ttft_s, **_timeline(turn))


def step_problems(progress: object, kinds: tuple[str, ...] | None, open_kind: str = "answering") -> list[str]:
    """What is wrong with a stream's progress frames, as fixed words. Steps are numbered from 1
    without a gap; each states started then done with one number and kind, in the order the
    client read them; the last step (OPEN_KIND) states started only. KINDS is the expected
    kind of each step, or None for a turn that states its steps only by a switch: then no
    frame at all is also right."""
    if not isinstance(progress, list) or not all(isinstance(p, dict) for p in progress):
        return ["unreadable"]
    if not progress:
        return [] if kinds is None else ["no progress frames"]
    problems = []
    stated = [(p.get("step"), p.get("kind"), p.get("state")) for p in progress]
    *pairs, last = stated
    if len(pairs) % 2:
        problems.append("a step before the last has no done frame")
    for number, index in enumerate(range(0, len(pairs) - 1, 2), start=1):
        begun, ended = pairs[index], pairs[index + 1]
        if begun != (number, begun[1], "started") or ended != (number, begun[1], "done"):
            problems.append(f"step {number} is not started then done")
    if last != (len(pairs) // 2 + 1, open_kind, "started"):
        problems.append(f"the last frame is not the {open_kind} step starting")
    times = [p.get("at_s") for p in progress]
    if not all(isinstance(at, (int, float)) for at in times) or times != sorted(times):
        problems.append("frame times do not rise")
    started = tuple(kind for _, kind, state in stated if state == "started")
    if kinds is not None and started != tuple(kinds):
        problems.append("the steps are not the turn's")
    return problems


def _planning_seconds(progress: list[dict]) -> list[float]:
    begun = {p.get("step"): p.get("at_s") for p in progress if p.get("state") == "started"}
    return [round(p["at_s"] - begun[p.get("step")], 2) for p in progress
            if p.get("kind") == "planning" and p.get("state") == "done"
            and isinstance(p.get("at_s"), (int, float)) and isinstance(begun.get(p.get("step")), (int, float))]


def check_stream_steps(label: str, turn: dict, kinds: tuple[str, ...] | None, plan_s: float = 0.0) -> Verdict:
    """Each step is stated as it happens: a started and a done frame per step, in order, from
    the closed vocabulary only; the first with the headers, every one before the first model
    token, and a planning call's two frames a planning call apart (a replay at the end would
    put them together)."""
    progress = turn.get("progress")
    problems = step_problems(progress, kinds)
    frames = progress if isinstance(progress, list) and not problems else []
    planning = _planning_seconds(frames)
    token = _num(turn, "first_token_s")
    if any(turn.get(key) for key in ("stray_frames", "unparsed", "other_lines")):
        problems.append("a frame outside the contract")
    if frames:
        if frames[0]["at_s"] > HEADERS_BOUND_S:
            problems.append("the first step is not stated with the headers")
        if token is None or frames[-1]["at_s"] > token:
            problems.append("a step is stated after the first model token")
        if plan_s > 0 and (not planning or min(planning) < plan_s - 0.5):
            problems.append("a planning call's frames are not a planning call apart")
    return _v(f"paced-{label}-steps", not problems, problems=problems, frames=len(frames),
              steps=[p["kind"] for p in frames if p["state"] == "started"], planning_s=planning,
              plan_s=plan_s, first_step_s=frames[0]["at_s"] if frames else None)


def check_stream_answer(label: str, turn: dict, stream_s: float, mode: str) -> Verdict:
    """The answer arrives complete: text spread over the stand-in's stream time, a cited list,
    the final frame with its stop reason, then [DONE] and nothing after it, and no error
    frame. Only a tool-research answer opens with the agent's ledger and counts its calls
    (check_stream_calls); a research-mode answer counts its searches."""
    token, last = _num(turn, "first_token_s"), _num(turn, "last_content_s")
    ok = (turn.get("done_frame") is True and turn.get("after_done") == 0 and turn.get("finish") == "stop"
          and turn.get("error_frames") == 0 and (turn.get("content_chars") or 0) > 0
          and (turn.get("cited_lines") or 0) > 0 and (turn.get("citations") or 0) > 0
          and token is not None and last is not None and last - token >= stream_s - 1.0 > 0)
    if mode == "tool":
        ok = ok and turn.get("ledger") is True
    else:
        ok = (ok and mode in ("ordinary", "research") and turn.get("ledger") is False
              and "tool_research" not in turn and "observations" not in turn
              and (mode == "ordinary" or (turn.get("research_searches") or 0) >= 1))
    keep = ("content_chars", "cited_lines", "citations", "hits", "finish", "done_frame", "after_done",
            "error_frames", "ledger", "research_searches")
    return _v(f"paced-{label}-answer", ok, stream_s=stream_s, **_timeline(turn),
              **{key: turn[key] for key in keep if key in turn})


def tool_turn_steps(turn: dict) -> tuple[str, ...]:
    """The steps of the lane's tool-research turn, by the stop reason its final frame states;
    the longer sequence when it states none of the lane's (check_stream_calls then fails)."""
    summary = turn.get("tool_research")
    reason = summary.get("stop_reason") if isinstance(summary, dict) else None
    return TOOL_STEPS_BY_STOP.get(reason, TOOL_TURN_STEPS) if isinstance(reason, str) else TOOL_TURN_STEPS


def check_stream_calls(label: str, turn: dict) -> Verdict:
    """The lane's tool-research turn did real work inside its budget: the final frame counts
    one read, complete (the stand-in bridge's member), and one follow-up search of the
    manuals, and the stage ended because the planner said so or the search found nothing new,
    not because time or a limit ran out."""
    raw = turn.get("tool_research")
    summary: dict = raw if isinstance(raw, dict) else {}
    ok = (summary.get("source_calls") == 1 and summary.get("searches") == 1
          and summary.get("stop_reason") in TOOL_STOP_REASONS
          and turn.get("observation_outcomes") == ["complete"])
    return _v(f"paced-{label}-calls", ok, tool_research=turn.get("tool_research"),
              observation_outcomes=turn.get("observation_outcomes"))


def _failure_sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def check_stream_failed(label: str, turn: dict) -> Verdict:
    """A tool-research turn whose model-written search fails after the response started: the
    stream still starts at once and states its steps up to the search that failed, then one
    error frame with the fixed code and message and [DONE]: no answer text, no final frame,
    nothing after either, and no long silence on the way."""
    problems = step_problems(turn.get("progress"), TOOL_FAILED_STEPS, open_kind="search")
    ok = (not problems and turn.get("status") == 200 and "error" not in turn
          and _within(turn, "headers_s", HEADERS_BOUND_S)
          and _within(turn, "max_gap_s", KEEPALIVE_INTERVAL_S + GAP_SLACK_S)
          and turn.get("error_frames") == 1 and turn.get("error_code") == STREAM_FAILURE["code"]
          and turn.get("error_message_sha256") == _failure_sha256(STREAM_FAILURE["message"])
          and turn.get("frames_after_error") == 0 and turn.get("done_frame") is True
          and turn.get("after_done") == 0 and turn.get("content_chars") == 0 and turn.get("finish") is None
          and not any(turn.get(key) for key in ("stray_frames", "unparsed", "other_lines")))
    return _v(f"paced-{label}-failed", ok, problems=problems, error_frames=turn.get("error_frames"),
              error_code=turn.get("error_code"), frames_after_error=turn.get("frames_after_error"),
              done_frame=turn.get("done_frame"), content_chars=turn.get("content_chars"), **_timeline(turn))


def pipe_step_texts(kinds: tuple[str, ...]) -> list[str]:
    """The statuses the docs Pipe shows for a turn of these steps: started and done for each
    but the last, which is on show while it runs."""
    texts = []
    for number, kind in enumerate(kinds, start=1):
        texts.append(PIPE_STEP.format(step=number, text=PIPE_STEP_TEXTS[kind, "started"]))
        if number < len(kinds):
            texts.append(PIPE_STEP.format(step=number, text=PIPE_STEP_TEXTS[kind, "done"]))
    return texts


def _shown(polls: object, expected: list[str]) -> tuple[list[str], float | None, int | None]:
    """(the statuses last seen, when EXPECTED was first all on show, the first index that
    differs from EXPECTED) from the polls of a saved chat: (seconds, statuses) each."""
    seen = [(at, list(texts)) for at, texts in polls] if isinstance(polls, list) else []
    final = seen[-1][1] if seen else []
    shown_s = next((at for at, texts in seen if texts[:len(expected)] == expected), None)
    differs = next((i for i, text in enumerate(expected) if final[i:i + 1] != [text]), None)
    return final, shown_s, differs


def check_owui_steps(result: dict, polls: object, turns: tuple[tuple[str, ...], ...], ttft_s: float,
                     stream_s: float) -> Verdict:
    """The tool-research entry in Open WebUI: Open WebUI answers the request at once, the saved
    message shows the Pipe's status for every step, in order and long before the first model
    token, then one closing status that is not the failure label; the saved answer is complete
    with its sources after the whole paced time. TURNS are the step sequences the lane's turn
    may have (Open WebUI shows no stop reason); the statuses must be exactly one of them, the
    first one that fits."""
    judged = []
    for kinds in turns:
        expected = pipe_step_texts(kinds)
        final, shown_s, differs = _shown(polls, expected)
        judged.append((differs is None and len(final) == len(expected) + 1, expected, final, shown_s, differs))
    fits, expected, final, shown_s, differs = next((j for j in judged if j[0]), judged[0])
    done_s = _num(result, "done_s")
    ok = (result.get("completion_status") == 200 and check_answer(result).ok
          and _within(result, "headers_s", HEADERS_BOUND_S)
          and fits and final[-1] != PIPE_FAILED
          and shown_s is not None and shown_s <= min(OWUI_STEPS_SHOWN_S, ttft_s / 2)
          and done_s is not None and done_s >= ttft_s + stream_s > 0)
    keep = (*TIMING_KEYS, "completion_status", "done", "content_chars", "source_chips", "source_documents")
    return _v("paced-owui-tool-steps", ok, statuses=len(final), expected_statuses=len(expected) + 1,
              first_difference=differs, steps_shown_s=shown_s, bound_s=HEADERS_BOUND_S,
              **{k: result[k] for k in keep if k in result})


def check_owui_failed(result: dict, polls: object, content_sha256: str | None) -> Verdict:
    """The failed search in Open WebUI: the statuses up to the search, the failure label as
    the closing status, and the Pipe's fixed text as the whole saved message, with no source."""
    expected = [*pipe_step_texts(TOOL_FAILED_STEPS), PIPE_FAILED]
    final, _shown_s, differs = _shown(polls, expected)
    ok = (result.get("completion_status") == 200 and result.get("done") is True
          and differs is None and len(final) == len(expected)
          and content_sha256 == _failure_sha256(PIPE_FAILURE_TEXT) and result.get("source_chips") == 0)
    return _v("paced-owui-tool-failed", ok, statuses=len(final), expected_statuses=len(expected),
              first_difference=differs, fixed_text=content_sha256 == _failure_sha256(PIPE_FAILURE_TEXT),
              done=result.get("done"), done_s=result.get("done_s"), source_chips=result.get("source_chips"),
              completion_status=result.get("completion_status"))


def _env_of(deploy: dict, container: str) -> dict[str, object]:
    containers = _pod_spec(deploy).get("containers") or []
    env = next((c.get("env") or [] for c in containers if c.get("name") == container), [])
    return {e.get("name"): e.get("value") for e in env}


def catalogue_line(log_text: str) -> dict | None:
    """The agent's last tool_research_catalogue start-up line in one pod's log, else None."""
    found = None
    for line in log_text.splitlines():
        try:
            doc = json.loads(line)
        except ValueError:
            continue
        if isinstance(doc, dict) and doc.get("action") == "tool_research_catalogue":
            found = doc
    return found


def check_tool_research_on(agent: dict, openwebui: dict, catalogues: list[dict | None], listed_models: list[str]) -> Verdict:
    """docs/deploy.md's checks after turning tool research on: both sides carry the switch,
    every agent replica's start-up line offers every listed tool (a replica that read the
    bridge too early offers none and refuses the turns that reach it), and the entry is
    listed for the docs user."""
    agent_env, owui_env = _env_of(agent, "agent"), _env_of(openwebui, "openwebui")
    tools = len(TOOL_RESEARCH_TOOLS)
    offered = [None if line is None else (line.get("tools"), line.get("listed"), "error" in line)
               for line in catalogues]
    ok = (agent_env.get("TOOL_RESEARCH_ENABLED") == "true"
          and agent_env.get("TOOL_RESEARCH_TOOLS") == ",".join(TOOL_RESEARCH_TOOLS)
          and owui_env.get("RAG_TOOL_RESEARCH") == "true"
          and bool(offered) and all(line == (tools, tools, False) for line in offered)
          and TOOL_RESEARCH_MODEL in listed_models)
    return _v("tool-research-on", ok, agent_mode=agent_env.get("TOOL_RESEARCH_ENABLED"),
              agent_tools=agent_env.get("TOOL_RESEARCH_TOOLS"), openwebui_switch=owui_env.get("RAG_TOOL_RESEARCH"),
              replicas=len(offered), offered=[None if line is None else list(line) for line in offered],
              entry_listed=TOOL_RESEARCH_MODEL in listed_models)


def check_search_audit(log_text: str, good_tag: str, failed_tag: str) -> Verdict:
    """The agent's audit lines of the model-written searches, every replica's log: one
    complete search for the direct probe's turn and one failed for the failed probe's, and
    under the Open WebUI user's tag exactly one of each: Open WebUI and the Pipe sent each
    turn once and repeated nothing after the failure."""
    by_tag: dict[str, list[object]] = {}
    for line in log_text.splitlines():
        try:
            doc = json.loads(line)
        except ValueError:
            continue
        if isinstance(doc, dict) and doc.get("action") == "live_fetch" and doc.get("tools") == ["manuals_search"]:
            by_tag.setdefault(str(doc.get("audit_tag")), []).append(doc.get("degraded"))
    others = [outcomes for tag, outcomes in by_tag.items() if tag not in (good_tag, failed_tag)]
    ok = (by_tag.get(good_tag) == [None] and by_tag.get(failed_tag) == [STREAM_FAILURE["code"]]
          and len(others) == 1 and sorted(map(str, others[0])) == sorted(["None", STREAM_FAILURE["code"]]))
    return _v("paced-tool-audit", ok, tags=len(by_tag), direct_good=by_tag.get(good_tag),
              direct_failed=by_tag.get(failed_tag), other_tags=len(others),
              other_outcomes=sorted(map(str, others[0])) if len(others) == 1 else None)


BLOCKED_OK = ("proxy-403", "sidecar-nul-400")


def check_blocked(results: dict[str, str], allowed_control: int) -> Verdict:
    """Every listed path is refused by the pod's allow-list sidecar; the control path still works."""
    not_blocked = {p: r for p, r in sorted(results.items()) if r not in BLOCKED_OK}
    return _v("blocked-paths", bool(results) and not not_blocked and allowed_control == 200,
              paths=len(results), classes=sorted(set(results.values())), not_blocked=not_blocked,
              allowed_control=allowed_control)


def classify_blocked(status: int, body: bytes, path: str = "") -> str:
    """The allow-list answers 403 'denied'; the only other accepted refusal is the sidecar's nginx 400 for
    a NUL byte in the decoded path (asked on the pod's own listener, so the router cannot have answered)."""
    if status == 403 and body == b"denied\n":
        return "proxy-403"
    if status == 400 and path.endswith("%00") and b"<center>nginx</center>" in body:
        return "sidecar-nul-400"
    return f"HTTP {status}"


def check_refusals(signup_status: int, login_form_enabled: object, password_signin_status: int) -> Verdict:
    """Signup and the password login form are off (single sign-on is the only way in)."""
    ok = signup_status != 200 and login_form_enabled is False and password_signin_status != 200
    return _v("sso-only", ok, signup_status=signup_status, login_form_enabled=login_form_enabled,
              password_signin_status=password_signin_status)


def check_admin_edit_reverts(before: object, edited: object, after: object, config_rows: int) -> Verdict:
    """C1: a live admin edit took effect, never reached the database, and a restart restored the pinned value."""
    ok = edited != before and after == before and config_rows == 0
    return _v("admin-edit-reverts", ok, edit_took_effect=edited != before, restored_after_restart=after == before,
              config_rows=config_rows)


def check_persistence(before: dict, after: dict) -> Verdict:
    """Restart on the RWO claim: chats, the Rosetta Function bytes and the model grant survived."""
    lost = sorted(set(before["chat_ids"]) - set(after["chat_ids"]))
    ok = (not lost and before["function_sha256"] == after["function_sha256"] and bool(after["function_sha256"])
          and after["models"] == DOCS_MODELS and after["pod_uid"] != before["pod_uid"])
    return _v("restart-persistence", ok, chats_before=len(before["chat_ids"]), chats_after=len(after["chat_ids"]),
              chats_lost=len(lost), function_unchanged=before["function_sha256"] == after["function_sha256"],
              docs_only_after=after["models"] == DOCS_MODELS, pod_replaced=after["pod_uid"] != before["pod_uid"])


def check_function_hash(stored_sha256: str | None, repo_sha256: str) -> Verdict:
    """The installed Rosetta Function is byte-identical to the repository Pipe."""
    return _v("pipe-hash", stored_sha256 == repo_sha256, match=stored_sha256 == repo_sha256)


def check_purge(old_chat_present_after: bool, fresh_chat_present_after: bool, orphan_upload_present_after: bool,
                canary_files_after: list[str], purge_status: dict, next_chat: dict) -> Verdict:
    """S2: aged chat and orphan upload gone, fresh chat kept, and the next ordinary question works."""
    # The sidecar may run between backdating and our run, so the claim's state decides; the counters
    # need only show the last run succeeded with no failures.
    counters_ok = purge_status.get("consecutive_failures") == 0 and bool(purge_status.get("last_success"))
    answered = check_answer(next_chat).ok
    ok = (not old_chat_present_after and fresh_chat_present_after and not orphan_upload_present_after
          and not canary_files_after and counters_ok and answered)
    return _v("retention-purge", ok, aged_chat_gone=not old_chat_present_after,
              fresh_chat_kept=fresh_chat_present_after, orphan_upload_gone=not orphan_upload_present_after,
              canary_files_after=len(canary_files_after), purge_counters_ok=counters_ok,
              next_chat_answered=answered)


def parse_purge_status(text: str) -> dict:
    """.mainframe-rag-purge.json next to the database; unreadable means not ok."""
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def scan_logs(logs: dict[str, str], canaries: dict[str, str]) -> Verdict:
    """No canary (question text, password, key) occurs in any container log; counts only."""
    hits: dict[str, list[str]] = {}
    for source, text in logs.items():
        found = sorted(label for label, needle in canaries.items() if needle and needle in text)
        if found:
            hits[source] = found
    scanned = sum(len(t) for t in logs.values())
    return _v("log-canary", bool(logs) and scanned > 0 and not hits, sources=sorted(logs), bytes_scanned=scanned,
              canaries=len(canaries), leaks=hits)


def check_api_alongside(probe: dict) -> Verdict:
    """The agent API answers on its own next to Open WebUI: /healthz is ready and one direct /v1/chat
    turn finishes `stop` with content and non-inferred citations. `probe` is the in-pod summary
    (statuses and counts only)."""
    ok = (probe.get("healthz") == 200 and probe.get("chat") == 200 and probe.get("finish_reason_stop") is True
          and probe.get("content_chars", 0) > 0 and probe.get("citations", 0) > 0
          and probe.get("citations_inferred") is False)
    return _v("api-alongside", ok, healthz_status=probe.get("healthz"), chat_status=probe.get("chat"),
              finish_reason_stop=probe.get("finish_reason_stop") is True,
              content_chars=probe.get("content_chars", 0), citations=probe.get("citations", 0),
              citations_inferred=probe.get("citations_inferred"))


# None may remain after the K1 rollback (docs/deploy.md); the claim rag-openwebui-data is kept.
OPENWEBUI_OBJECTS = (
    "deployment.apps/rag-openwebui", "service/rag-openwebui", "route.route.openshift.io/rag-openwebui",
    "networkpolicy.networking.k8s.io/rag-openwebui", "configmap/rag-openwebui-pipe",
    "configmap/rag-openwebui-proxy", "configmap/rag-openwebui-idp-ca",
)


def check_pipe_absent_before_key(function_sha256: str | None, admin_role: str | None) -> Verdict:
    """Site procedure step 3: a deploy before the Secret has admin-api-key installs no Function, so its
    'docs Pipe NOT installed' notice is true, and the IdP admin role reaches Open WebUI (step 4 can run)."""
    ok = function_sha256 is None and admin_role == "admin"
    return _v("pipe-absent-before-key", ok, function_installed=function_sha256 is not None,
              admin_signed_in=admin_role == "admin")


def check_rollback_recorded(chat_ids: list[str], claim_uid: str) -> Verdict:
    """Before K1: there are chats to lose and a claim to keep, so the rollback checks can fail."""
    return _v("rollback-recorded", bool(chat_ids) and bool(claim_uid), chats=len(chat_ids), claim=bool(claim_uid))


def check_rollback_off(remaining: list[str], claim_before: str, claim_after: str, pods: int, api_ok: bool) -> Verdict:
    """K1 off: no Open WebUI object or pod remains, the claim is the same object, the agent API still answers."""
    kept = bool(claim_before) and claim_after == claim_before
    ok = not remaining and kept and pods == 0 and api_ok
    return _v("rollback-off", ok, remaining=sorted(remaining), claim_kept=kept, pods=pods, api_ok=api_ok)


def check_rollback_on(before: dict, after: dict, repo_sha256: str, next_chat_ok: bool) -> Verdict:
    """K1 on again: same claim, every chat, the grant and the repository Pipe are back; the next chat answers."""
    lost = sorted(set(before["chat_ids"]) - set(after["chat_ids"]))
    kept = bool(before["claim_uid"]) and after["claim_uid"] == before["claim_uid"]
    ok = (bool(before["chat_ids"]) and not lost and kept and after["function_sha256"] == repo_sha256
          and after["models"] == DOCS_MODELS and next_chat_ok)
    return _v("rollback-on", ok, chats_before=len(before["chat_ids"]), chats_lost=len(lost), claim_kept=kept,
              pipe_is_repository=after["function_sha256"] == repo_sha256,
              docs_only=after["models"] == DOCS_MODELS, next_chat_answered=next_chat_ok)


def check_copy_later(later: list[str], answered: bool) -> Verdict:
    """After the copy-out: an answered chat exists that the copy lacks, so the restore check can fail."""
    return _v("copy-later", bool(later) and answered, later_chats=len(later), answered=answered)


def check_restored(later: list[str], after: list[str]) -> Verdict:
    """After the restore and A's deploy: no chat written after the copy-out survives."""
    survived = sorted(set(later) & set(after))
    return _v("restore-dropped-later", bool(later) and not survived, later_chats=len(later), survived=len(survived))


RATING_ACTION = "mainframe_rag_rating"  # provision_pipe.py ACTION_ID (with ratings on)
TEAM_TOOL_ID = "server:mcp:splunk"  # the chart's TOOL_SERVER_CONNECTIONS entry (info.id splunk)
TEAM_MODEL_PREFIX = "team."  # OPENAI_API_CONFIGS prefix_id with one gateway on; several render team-<gateway>.
TOOL_SERVER_PREFIX = "server:mcp:"  # every chart tool-server entry (TOOL_SERVER_CONNECTIONS, type mcp)


def check_gateway_start(log_text: str, ready: bool, templates: int) -> Verdict:
    """The gateway's start-up line shows its backend check passed (bearer mode) and the pod is Ready."""
    starts = []
    for line in log_text.splitlines():
        try:
            doc = json.loads(line)
        except ValueError:
            continue
        if isinstance(doc, dict) and doc.get("action") == "splunk_gateway_start":
            starts.append(doc)
    last = starts[-1] if starts else {}
    ok = (ready and last.get("decision") == "ok" and last.get("mode") == "bearer"
          and last.get("templates") == templates)
    return _v("team-gateway-start", ok, ready=ready, starts=len(starts), decision=last.get("decision"),
              mode=last.get("mode"), protocol=last.get("protocol"), templates=last.get("templates"))


def check_relogin(logins: dict[str, dict]) -> Verdict:
    """Both users sign in again after the team-tools re-render: the IdP CA now reaches Open WebUI only
    inside the complete bundle (SSL_CERT_FILE, no ca-trust init container)."""
    signed = {user: bool(result.get("signed_in")) for user, result in sorted(logins.items())}
    return _v("team-relogin", bool(signed) and all(signed.values()), signed_in=signed)


def _ids(models: list[dict]) -> list[str]:
    return sorted(str(m.get("id")) for m in models)


def _tool_ids(model: dict) -> list:
    return list((((model.get("info") or {}).get("meta") or {}).get("toolIds")) or [])


def check_team_model_admin_only(team_user_models: list[dict], admin_models: list[dict], team_model: str) -> Verdict:
    """Before the admin step only admins see the connection model. v0.13.4 lists model_ids without asking
    LiteLLM, so this proves registration only; check_team_chat proves the key and path."""
    ok = team_model in _ids(admin_models) and team_model not in _ids(team_user_models)
    return _v("team-model-admin-only-before-grant", ok, admin_sees=team_model in _ids(admin_models),
              team_user_sees=team_model in _ids(team_user_models))


def _builtin_tools_on(model: dict) -> bool:
    """Whether a browser turn of this model carries Open WebUI's built-in tools: v0.13.4 reads the row's
    `meta.capabilities.builtin_tools` and an absent key is on (utils/middleware.py). Off is `false` only."""
    capabilities = ((model.get("info") or {}).get("meta") or {}).get("capabilities") or {}
    return capabilities.get("builtin_tools", True) is not False


def check_team_model_row(status: int, row: dict | None, group_id: str) -> Verdict:
    """The admin step (docs/deploy.md step 9) as stored: an override row of the connection model itself
    (no base model), the Splunk tool, native function calling, Open WebUI's built-in tools off, read
    for the team group only."""
    row = row or {}
    grants = sorted((g.get("principal_type"), g.get("principal_id"), g.get("permission"))
                    for g in row.get("access_grants") or [])
    builtin_tools = _builtin_tools_on({"info": row})
    ok = (bool(group_id) and status == 200 and row.get("base_model_id") is None
          and _tool_ids({"info": row}) == [TEAM_TOOL_ID]
          and (row.get("params") or {}).get("function_calling") == "native"
          and not builtin_tools
          and grants == [("group", group_id, "read")])
    return _v("team-model-row", ok, status=status, base_model=row.get("base_model_id"), tools=_tool_ids({"info": row}),
              function_calling=(row.get("params") or {}).get("function_calling"), builtin_tools=builtin_tools,
              grants=len(grants))


def check_t4_models(team_user_models: list[dict], docs_user_models: list[dict], team_model: str,
                    docs_models: list[str]) -> Verdict:
    """ADR-0010 T4 in /api/models: the team user sees the Docs models and the Team model with the Splunk
    tool; the docs user sees the Docs models only; no Docs model carries a tool."""
    team_ids, docs_ids = _ids(team_user_models), _ids(docs_user_models)
    team_entry = next((m for m in team_user_models if m.get("id") == team_model), {})
    docs_with_tools = sorted({str(m.get("id")) for m in team_user_models + docs_user_models
                              if m.get("id") in docs_models and _tool_ids(m)})
    ok = (team_ids == sorted([*docs_models, team_model]) and docs_ids == sorted(docs_models)
          and _tool_ids(team_entry) == [TEAM_TOOL_ID] and not docs_with_tools)
    return _v("t4-models", ok, team_user_models=team_ids, docs_user_models=docs_ids,
              team_model_tools=_tool_ids(team_entry), docs_models_with_tools=docs_with_tools)


def check_team_models_one_tool_set(admin_models: list[dict], team_models: list[str]) -> Verdict:
    """One Team model per tool set (ADR-0010 TD1, ADR-0011 D4; docs/deploy.md step 9) in an admin's
    /api/models, which lists every model: each expected Team model is there, and no model at all
    carries more than one tool server. This reads what the admin step stored, the tools a chat
    starts with; v0.13.4 takes a chat's tool ids from the request, so it is not a lock."""
    several = sorted(str(m.get("id")) for m in admin_models
                     if len({t for t in _tool_ids(m) if str(t).startswith(TOOL_SERVER_PREFIX)}) > 1)
    missing = sorted(set(team_models) - set(_ids(admin_models)))
    return _v("team-model-one-tool-set", bool(team_models) and not missing and not several,
              models_with_several_tool_servers=several, team_models_missing=missing)


def check_team_models_builtin_tools_off(admin_models: list[dict], team_models: list[str]) -> Verdict:
    """Open WebUI's built-in tools are off on every Team model (docs/deploy.md step 9) in an admin's
    /api/models: each expected Team model is there with `capabilities.builtin_tools` false. On, which
    is the default, a browser turn also carries Open WebUI's own tools, the readers of the user's
    other chats among them. This reads the applied row; no lane turn is a browser turn."""
    listed = {str(m.get("id")): m for m in admin_models}
    missing = sorted(set(team_models) - set(listed))
    on = sorted(m for m in set(team_models) & set(listed) if _builtin_tools_on(listed[m]))
    return _v("team-model-builtin-tools-off", bool(team_models) and not missing and not on,
              team_models_with_builtin_tools=on, team_models_missing=missing)


def check_t4_tools(team_status: int, team_tools: list[dict], docs_status: int, docs_tools: list[dict]) -> Verdict:
    """ADR-0010 T4 in /api/v1/tools/ (through the proxy): the tool server is listed for the team member only."""
    team_ids, docs_ids = _ids(team_tools), _ids(docs_tools)
    ok = team_status == 200 and docs_status == 200 and TEAM_TOOL_ID in team_ids and TEAM_TOOL_ID not in docs_ids
    return _v("t4-tools", ok, team_status=team_status, docs_status=docs_status, team_user_tools=team_ids,
              docs_user_tools=docs_ids)


def check_mcp_handshake(team: dict, docs: dict, templates: list[str]) -> Verdict:
    """Open WebUI's own MCP handshake (.../server:mcp:splunk/specs) per user: the team user gets the
    gateway's template tools, the docs user is refused (404, access denied)."""
    ok = team.get("status") == 200 and team.get("names") == sorted(templates) and docs.get("status") == 404
    return _v("team-mcp-handshake", ok, team_status=team.get("status"), team_tools=team.get("names"),
              docs_status=docs.get("status"))


def check_tool_call(result: dict, templates: list[str]) -> Verdict:
    """A template tool called by Open WebUI's MCP client in its pod: rows come back untrusted-framed and redacted."""
    ok = (result.get("key_expanded") is True and result.get("tools") == sorted(templates)
          and isinstance(result.get("rows"), int) and result["rows"] > 0 and result.get("framed") is True
          and result.get("redacted") is True and result.get("raw_secret_seen") is False)
    return _v("team-tool-call", ok, **{k: result.get(k) for k in
                                         ("auth_type", "key_expanded", "tools", "rows", "framed", "redacted",
                                          "raw_secret_seen", "error")})


def check_team_chat(team: dict, docs_status: int) -> Verdict:
    """The Team model answers the team user through LiteLLM with Open WebUI's own key; the docs user
    cannot use it (v0.13.4 answers a failed model-access check with 400 "Model not found")."""
    ok = (team.get("completion_status") == 200 and team.get("content_chars", 0) > 0 and bool(team.get("done_frame"))
          and docs_status in (400, 401, 403, 404))
    return _v("team-model-chat", ok, team_status=team.get("completion_status"),
              team_content_chars=team.get("content_chars"), team_done=team.get("done_frame"), docs_status=docs_status)


def check_t4_closed(proxy: dict[str, str], function_ids: list[str], user_model_create: int) -> Verdict:
    """ADR-0010 T4 with team tools on: the proxy still 403s the tool-server, connection and task APIs; the
    only Functions are the repository's; a user cannot create a model."""
    open_paths = sorted(path for path, result in proxy.items() if result != "proxy-403")
    ok = (bool(proxy) and not open_paths and DOCS_FUNCTION in function_ids
          and set(function_ids) <= {DOCS_FUNCTION, RATING_ACTION} and user_model_create in (401, 403))
    return _v("t4-closed-surfaces", ok, paths=len(proxy), not_refused=open_paths, functions=function_ids,
              user_model_create=user_model_create)


def check_team_network(probes: dict[str, int]) -> Verdict:
    """egress_probe.py exit codes: an outside pod reaches LiteLLM, not the gateway; Open WebUI reaches the
    gateway and LiteLLM, not Splunk; the gateway reaches Splunk, not LiteLLM or the agent."""
    failed = sorted(name for name, rc in probes.items() if rc != 0)
    return _v("team-network", bool(probes) and not failed, probes=len(probes), failed=failed)


ZOS_MARKER = "[z/OS observation]"  # live_state.ZOS_OBSERVATION_MARKER (pinned equal by test)
ZOS_MOCK_DIR = "/etc/mainframe-rag/zos-mock"  # acceptance.sh's lane-only fixture mount
ZOS_AGENT_ENV = ("ZOWE_MCP_ENABLED", "ZOWE_MCP_BASE_URL", "ZOWE_MCP_AUTH_TOKEN", "ZOWE_MCP_DRY_RUN",
                 "ZOWE_MCP_PIPE_SECRET")
ZOS_DENIED_TEXT = "the target is not on the approved list. This answer uses the manuals only."


def zos_fixture_key(items: dict[str, str], target: str) -> str:
    """The fixture ConfigMap key mounted as TARGET's member (datasets/<DSN>/<MEMBER>)."""
    dsn, _, member = target.rstrip(")").partition("(")
    want = f"datasets/{dsn}/{member}"
    return next(key for key, path in items.items() if path == want)


def _zos_turn_ok(turn: dict, secret: str = "file") -> bool:
    return (turn.get("status") == 200 and turn.get("done") is True and bool(turn.get("finish_reason"))
            and int(turn.get("citations") or 0) >= 1 and turn.get("pipe_secret") == secret
            and not turn.get("error"))


def _zos_turn_detail(turn: dict) -> dict:
    obs = turn.get("zos_observation") or {}
    return {"status": turn.get("status"), "error": turn.get("error"), "pipe_secret": turn.get("pipe_secret"),
            "done": turn.get("done"), "finish_reason": turn.get("finish_reason"),
            "citations": turn.get("citations"), "outcome": obs.get("outcome"), "code": obs.get("code"),
            "bytes": obs.get("bytes"), "feedback_suppressed": turn.get("feedback_suppressed"),
            "marker_in_content": turn.get("marker_in_content")}


def check_zos_read(turn: dict, target: str, fixture_bytes: int) -> Verdict:
    """An allowlisted member read: first line cites it (marker, outcome complete), the observation carries
    exactly the fixture's bytes, the turn stays out of feedback, and the manuals answer is cited."""
    obs = turn.get("zos_observation") or {}
    first = str(turn.get("first_line") or "")
    notice_ok = (first.startswith(f"{ZOS_MARKER} {target}: read from z/OS, acquired_at ")
                 and first.endswith(", outcome: complete."))
    ok = (_zos_turn_ok(turn) and notice_ok and turn.get("marker_in_content") is True
          and obs.get("target") == target and obs.get("outcome") == "complete" and obs.get("code") is None
          and obs.get("truncated") is False and bool(obs.get("acquired_at")) and obs.get("bytes") == fixture_bytes
          and turn.get("feedback_suppressed") is True)
    return _v("zos-read-complete", ok, notice_ok=notice_ok, expected_bytes=fixture_bytes, **_zos_turn_detail(turn))


def check_zos_denied(turn: dict, target: str) -> Verdict:
    """A member outside the allowlist: outcome denied in the fixed line and the observation (0 bytes),
    no observation marker or member text, and the manuals answer still served."""
    obs = turn.get("zos_observation") or {}
    first = str(turn.get("first_line") or "")
    notice_ok = (first.startswith(f"z/OS read of {target} not used")
                 and first.endswith(f", outcome: denied (denied): {ZOS_DENIED_TEXT}"))
    ok = (_zos_turn_ok(turn) and notice_ok and turn.get("marker_in_content") is False
          and not turn.get("fixture_seen") and obs.get("target") == target and obs.get("outcome") == "denied"
          and obs.get("code") == "denied" and obs.get("bytes") == 0 and turn.get("feedback_suppressed") is True)
    return _v("zos-read-denied", ok, notice_ok=notice_ok, fixture_seen=len(turn.get("fixture_seen") or []),
              **_zos_turn_detail(turn))


def check_zos_ordinary(turn: dict) -> Verdict:
    """The next manuals-only request: a normal cited answer, no z/OS line, observation or feedback suppression."""
    ok = (_zos_turn_ok(turn) and int(turn.get("content_chars") or 0) > 0 and not turn.get("first_line")
          and turn.get("zos_observation") is None and turn.get("feedback_suppressed") is None
          and turn.get("marker_in_content") is False)
    return _v("zos-next-ordinary", ok, content_chars=turn.get("content_chars"), **_zos_turn_detail(turn))


ZOS_BYPASS_MODES = {"none": "zos-bypass-no-secret", "wrong": "zos-bypass-wrong-secret"}


def check_zos_bypass(turn: dict, secret: str) -> Verdict:
    """The read question without the Pipe's secret (SECRET "none": no header; "wrong": right shape, wrong
    value): answered exactly as with reads off, with no z/OS line, observation, marker or fixture text."""
    ok = (secret in ZOS_BYPASS_MODES and _zos_turn_ok(turn, secret) and int(turn.get("content_chars") or 0) > 0
          and not turn.get("first_line") and turn.get("zos_observation") is None
          and turn.get("feedback_suppressed") is None and turn.get("marker_in_content") is False
          and not turn.get("fixture_seen"))
    return _v(ZOS_BYPASS_MODES.get(secret, "zos-bypass"), ok, content_chars=turn.get("content_chars"),
              fixture_seen=len(turn.get("fixture_seen") or []), **_zos_turn_detail(turn))


def check_zos_audit(log_text: str, tag: str, read_target: str, denied_target: str, read_bytes: int) -> Verdict:
    """live_fetch audit lines with this run's tag (ADR-0012 D3(d)): exactly the read (bytes >= the member's,
    framed by the bridge) and the denied read (0 bytes); the other turns made none."""
    records = []
    for line in log_text.splitlines():
        try:
            doc = json.loads(line)
        except ValueError:
            continue
        if isinstance(doc, dict) and doc.get("action") == "live_fetch" and doc.get("audit_tag") == tag:
            records.append(doc)
    by_target = {tuple(r.get("targets") or []): r for r in records}
    read = by_target.get((read_target,), {})
    denied = by_target.get((denied_target,), {})
    read_ok = (read.get("tools") == ["dataset_read"] and isinstance(read.get("bytes"), int)
               and read["bytes"] >= read_bytes > 0 and read.get("degraded") is None)
    denied_ok = denied.get("tools") == [] and denied.get("bytes") == 0 and denied.get("degraded") == "denied"
    ok = len(records) == 2 and read_ok and denied_ok
    return _v("zos-audit", ok, records=len(records), read_bytes=read.get("bytes"), member_bytes=read_bytes,
              read_degraded=read.get("degraded"),
              denied_bytes=denied.get("bytes"), denied_degraded=denied.get("degraded"))


ZOS_AUTH_EXPECTED = {"healthz": 200, "no-bearer": 401, "wrong-bearer": 401, "agent-bearer": 200}


def check_zos_bridge_auth(statuses: dict[str, int]) -> Verdict:
    """From the agent pod: /mcp 401s a missing or wrong bearer, answers the agent's own; /healthz stays open."""
    return _v("zos-bridge-auth", statuses == ZOS_AUTH_EXPECTED, statuses=statuses)


def _pod_spec(deploy: dict) -> dict:
    return ((deploy.get("spec") or {}).get("template") or {}).get("spec") or {}


def _pod_labels(deploy: dict) -> dict:
    return (((deploy.get("spec") or {}).get("template") or {}).get("metadata") or {}).get("labels") or {}


def check_zos_bridge_mock(live: dict, rendered: dict, ready: bool) -> Verdict:
    """The live bridge is the chart's Deployment plus only --mock ZOS_MOCK_DIR and one fixture volume; the
    label stays app: rag-mcp-ftp so the chart's own Service and NetworkPolicy are what the lane proves."""
    live_pod, render_pod = _pod_spec(live), _pod_spec(rendered)
    live_c, render_c = live_pod.get("containers") or [], render_pod.get("containers") or []
    same = len(live_c) == len(render_c) == 1 and all(
        live_c[0].get(key) == render_c[0].get(key) for key in ("name", "image", "command", "env"))
    mounts = [m for m in (live_c[0].get("volumeMounts") or []) if m not in (render_c[0].get("volumeMounts") or [])] \
        if same else []
    volumes = [v for v in live_pod.get("volumes") or [] if v not in (render_pod.get("volumes") or [])]
    mock_ok = (same and live_c[0].get("args") == ["--mock", ZOS_MOCK_DIR]
               and [m.get("mountPath") for m in mounts] == [ZOS_MOCK_DIR]
               and [(v.get("configMap") or {}).get("name") for v in volumes] == ["zos-mock-fixtures"])
    labels_ok = _pod_labels(live) == _pod_labels(rendered) == {"app": "rag-mcp-ftp"}
    return _v("zos-bridge-mock", bool(ready and same and mock_ok and labels_ok), ready=ready, chart_container=same,
              mock_args=mock_ok, labels=labels_ok, extra_volumes=len(volumes))


def check_zos_agent_env(live_env: list[dict], rendered_env: list[dict], unreachable_lines: int) -> Verdict:
    """The live ZOWE_MCP_* env equals the chart's render, and no zowe_mcp_unreachable line from the new pod."""
    def zowe(env: list[dict]) -> list[dict]:
        return [e for e in env if str(e.get("name", "")).startswith("ZOWE_MCP_")]
    live, render = zowe(live_env), zowe(rendered_env)
    names = sorted(e["name"] for e in render)
    ok = bool(render) and live == render and names == sorted(ZOS_AGENT_ENV) and unreachable_lines == 0
    return _v("zos-agent-env", ok, names=names, equal_to_render=live == render, unreachable=unreachable_lines)


def check_zos_network(probes: dict[str, int]) -> Verdict:
    """egress_probe.py exit codes: an outside pod reaches the agent but not the bridge; the agent reaches the
    bridge; the bridge reaches neither the agent nor the API server."""
    failed = sorted(name for name, rc in probes.items() if rc != 0)
    return _v("zos-network", bool(probes) and not failed, probes=len(probes), failed=failed)


def overall(verdicts: list[Verdict]) -> bool:
    return bool(verdicts) and all(v.ok for v in verdicts)
