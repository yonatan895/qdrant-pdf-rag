# Metric and trace contract map (backend-independent)

Status: investigation queries, not dashboards. Every name, label, operation,
and tag below was captured from the live dev stack (agent on `origin/main`
plus the uncommitted dev-only `METRICS_ENABLED` passthrough; no app-code
change) and every query was verified against that live data: PromQL by
label-existence plus bucket-shape math over parsed exposition, trace lookups
by executing them (on Jaeger at capture; J1–J3 below now target OpenObserve). No Prometheus runs in dev, so PromQL was not executed by
an engine; no 5xx occurred, so the ERROR-status lookup is contract-derived,
not live-tested.

## Prometheus exposition (`GET /metrics`, opt-in via `metrics_enabled`)

Source names are OTel instrument names; on the wire dots become underscores,
counters gain `_total`, and histograms gain their unit suffix (`_seconds`,
`_milliseconds`; unitless instruments gain nothing). `otel_scope_*` labels
are exporter artifacts (constant per process), not query dimensions.

| OTel instrument | Stored series | Type | Unit | Labels |
|---|---|---|---|---|
| `rag.requests.total` | `rag_requests_total` | counter | `1` | `endpoint`, `query_class`, `outcome`, `verification_state` |
| `rag.request.duration` | `rag_request_duration_seconds_{bucket,count,sum}` | histogram | `s` | same four as the counter |
| `rag.retrieval.hits` | `rag_retrieval_hits_{bucket,count,sum}` | histogram | `1` | `endpoint`, `query_class` only (no outcome) |
| `rag.llm.ttft` | `rag_llm_ttft_milliseconds_{bucket,count,sum}` | histogram | `ms` | `model` only |

Label vocabularies (bounded by construction; anything else never becomes a label):

- `endpoint`: `search`, `answer`, `chat` (anything else is not counted). No
  series carries `console` since the operator console was removed (ADR-0018):
  a dashboard that filters on it shows an empty series.
- `query_class`: classifier output (`nl` observed); `unknown` when unclassified.
- `outcome`: `ok` plus the fixed client/server outcome vocabulary (`invalid_request` observed).
- `verification_state`: member of `VERIFICATION_STATES` when known, else the
  key is dropped to the unlabeled series (never emitted empty) — match
  on `= "accepted"`, never on label presence.
- `model`: the deployed reasoning-model id (e.g. `Qwen/Qwen2.5-0.5B-Instruct`).
- `hits`/`ttft` are recorded only when the leg measured them (missing means
  unmeasured, never zero); framework-level 4xx records a counter with no
  duration/hits companions beyond the shared series shape.

Buckets (pinned in `metrics.py`, verified cumulative on the wire):

- duration (s): `0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300`
- ttft (ms): `10, 50, 100, 250, 500, 1000, 2500, 5000, 10000, 30000, 60000`
- hits: `0, 1, 2, 3, 5, 8, 13, 21, 40`

Privacy (verified by grep over full exposition): no query text, headings,
doc ids, keys, or tokens appear in any series.

<a id="answer-measurement-groups"></a>
## Answer measurement groups

The answer eval reports two groups apart
([protocol](eval.md#measurement-protocol)). They are eval-report fields, not
Prometheus series, and every value is a count, a duration or an id: no
question, answer or reasoning text enters a row field, a log or a report
through them. Distributions are nearest-rank p50/p95 (no interpolation) with
their own `n`; a row without a signal is left out, never counted as zero.
Token and timing distributions cover judged rows that made a model call; the
zero-hits short-circuit has no generation and is excluded.

Hardware-independent (`metrics.measurement.hardware_independent`): decisions
on quality and budgets use only these.

| Value | Definition | Source and limits |
|---|---|---|
| `pass_rate_by_class` | Judged rows passing, per `query_class`, with `n` | The eval's own verdicts |
| `truncation` | Share of model answers whose `finish_reason` is not `stop` | SSE `final` (`--stream`) or the in-process answer log. `n` is the rows with a known finish reason; `rate` is null when none is known |
| `generation_incomplete` | Share of judged rows served as `generation_incomplete` | The response's `verification_state`, on every transport. An upper bound on truncation: it also counts a finished answer with no usable body ([states](agent.md#answer-contract)) |
| `tokens.prompt_tokens`, `.completion_tokens`, `.reasoning_tokens` | Per-answer usage as the reasoning endpoint reported it | Same as `truncation`. `completion_tokens` includes reasoning tokens. `reasoning_split_rows` counts rows with a nonzero reasoning count: zero means the endpoint reported no split, not that the model did not reason |

Token counts are the served model's own tokenizer counts, so they are
independent of hardware but not of the model: compare them across arms of one
model, and re-measure after a model change.

Hardware-dependent (`metrics.measurement.hardware_dependent`): describe the
measured host and gateway only; never a decision input.

| Value | Definition | Source and limits |
|---|---|---|
| `ttft_ms` | Model-call start to the first visible content delta, on the agent's clock. Includes prompt prefill and all reasoning | SSE `final`; on the JSON path `Server-Timing: ttft`, present only with `LLM_STREAM` |
| `client_first_token_ms` | The eval's request start to its first SSE `token` event. Adds retrieval, admission queueing and the network to `ttft_ms` | `--stream` only |
| `llm_ms` | Whole model leg on the agent's clock | JSON `Server-Timing: llm` (the SSE response does not carry it) |
| `elapsed_ms` | The eval's request start to the complete response | Always |
| `decode_tps` | Visible tokens (`completion_tokens - reasoning_tokens`) per second between the first visible token and the end of generation: the client span `elapsed_ms - client_first_token_ms` under `--stream`, or `llm_ms - ttft_ms` when both server legs are known | Null unless every input is known and the span is positive. Overstated when the endpoint reports no reasoning split (thinking tokens stay in the numerator while their time does not); check `reasoning_split_rows`. The first delta's own tokens are in the numerator but precede the span, a small upward bias on short answers |

## Trace contract (OpenObserve service `mainframe-rag-agent`)

Operations and Kinds (15, matching the OBS-1B tree plus `chat.condense`, `answer.research_round` and `retrieve.identifier_lookup`):

- SERVER roots: `v1.search`, `v1.answer`, `v1.chat`
- CLIENT legs: `retrieve.embed`, `retrieve.prefetch`, `retrieve.rerank`, `llm.chat`, `chat.condense`, `retrieve.identifier_lookup` (one per exact identifier lookup; `rag.limit`, `rag.hits`; only with `IDENTIFIER_LOOKUPS_ENABLED` on)
- INTERNAL stages: `retrieve.search`, `retrieve.rrf`, `retrieve.diversify`, `prompt.build`, `answer.research_round`, `answer.tool_step`

Root-span tags by endpoint (all carry `http.request_id` except framework
rejections, which leave no trace — see below):

- `v1.search`: `rag.query_kind`, `rag.hits`, `rag.limit`
- `v1.answer`: plus `rag.stream`, `rag.evidence`, `rag.citations`, `rag.has_script`
- `v1.answer` and `v1.chat`, on a turn whose identifier lookups ran (absent otherwise): `rag.identifier_lookup_identifiers`, `rag.identifier_lookup_searches` (lookups that finished), `rag.identifier_lookup_absent` (of those, found nothing as written), `rag.identifier_lookup_failed`, `rag.identifier_lookup_added` (counts only, never an identifier)
- `v1.answer` and `v1.chat`, on a turn with read whole on and at least one hit (absent otherwise; docs/agent.md#read-whole): `rag.read_whole_mode` (`read` | `fallback`), `rag.read_whole_reason` (`no_reader` | `no_time` | `timeout` | `lookup_error`; on a fallback only), `rag.read_whole_found`, `rag.read_whole_packed`, `rag.read_whole_chunks`, `rag.read_whole_too_long`, `rag.read_whole_unread`, `rag.read_whole_missing`, and their parts `rag.read_whole_not_tried`, `rag.read_whole_unordered`, `rag.read_whole_incomplete`, `rag.read_whole_unresolved` (counts only, never a name)
- `v1.chat`: `rag.stream`, `rag.followup_mode` on follow-up turns (`literal` | `condensed` | `anchored`; a fixed label, never text; `literal` also covers a condensation that bypassed or fell back, `condensed` only a searched rewrite; anchored retrieval timings are the two legs' sums) (empty-hit runs also set `rag.query_kind`/`rag.hits: 0` on the root); on opted-in `/v1/chat*` research-mode turns (ADR-0013, absent when off or unrequested), `rag.research_mode` (`searched` | `planned` | `bypass`), `rag.research_rounds` (`0..6`, the Setting's ceiling), `rag.research_searches` (`1..7`), and `rag.research_stop_reason` (closed vocabulary, never text); on opted-in tool-research turns (ADR-0017, absent when off or unrequested), `rag.tool_research_steps` (`0..12`, the code's ceiling), `rag.tool_research_calls` (`0..6`), `rag.tool_research_searches` (`0..4`, the model-written manuals searches) and `rag.tool_research_stop_reason` (closed vocabulary, never text; `packed_cap` and `no_new_hits` are research mode's labels for the same stops; `packed_cap` here: no room is left under the cap and the manuals search is no longer offered, so the loop ended without a planning call because no other tool was left to offer, or the model asked for the search anyway; `search_limit` and `source_call_limit` name the other two ceilings in the same way)

Stage tags used by the queries: `retrieve.search` (`rag.query_kind`,
`rag.split_mode`, `rag.hits`, `rag.rerank_active`), `answer.research_round`
(`rag.research_round`, `rag.research_hits`, `rag.research_new_hits` — counts
only, never follow-up query text), `answer.tool_step` (`rag.tool_step`,
`rag.tool_step_action`, and after a call `rag.tool_step_source`,
`rag.tool_step_outcome`, plus the counts `rag.tool_step_hits` and
`rag.tool_step_new_hits` (the hits appended, after the packed cap) after a manuals search — closed labels and counts
only, never a target, argument, search query or planning text), `llm.chat`
(`llm.model`, `llm.ttft_ms`, `llm.{prompt,completion,total}_tokens`,
`llm.finish_reason`).

## Error-attribution split (verified)

| Failure | Trace | Metric |
|---|---|---|
| Framework validation 422 (e.g. empty query: `AnswerRequest.min_length=1` rejects before the handler runs) | none — no span exists | `rag_requests_total{outcome="invalid_request"}` |
| In-handler 4xx, or the same refusal as the error frame of a started stream (HTTP 200) | root ends UNSET (no ERROR tag) | same counter, handler-specific outcome |
| 5xx, or a failed stream (HTTP 200) | root status ERROR (`otel.status_code="ERROR"`) | same counter, server outcome |

A streaming chat turn that fails after its headers is HTTP 200 on the wire and in the access log. Its failure is the error frame, a non-`ok` `outcome` on `rag_requests_total`, the root span's ERROR status and the same handler log line the HTTP error wrote (the retrieval line with `error`, the endpoint's line with `outcome: deadline_exceeded` or with `code`, or `unhandled`). Alert on `outcome != "ok"` or on those lines, never on the HTTP status of a streaming chat turn.

Consequence: failed-request investigation starts at the metric
(`outcome!="ok"`), then pivots to traces only when a trace exists.

## Join keys

- Trace lookup: `service=mainframe-rag-agent` + `tags={"http.request_id":"…"}` —
  resolves exactly one trace (executed live).
- Logs carry the same `request_id`; the success response body carries it.
- Metrics have no `request_id` (cardinality law): metric→trace pivots go via
  time window + `endpoint`, never via a label.
- No exemplars are emitted: there is no metric→trace span link to follow.

## Boundary: gateway spans are not ours

The distributed trace also contains gateway spans (`litellm-local` locally).
The local gateway exports them only through an attribute allowlist
(operation, model, token usage, status — no content, key-derived metadata,
events or error text). The production gateway is platform-owned and its span
content is not ours to qualify, so investigation queries MUST still filter
`service=mainframe-rag-agent`. Nothing in this map depends on gateway span
shape.

## Shipped queries

`observability/queries/request-investigation.promql` (M1–M6) and the J1–J3
trace lookups, run in the OpenObserve trace search (`type=traces`, stream
`default`; [ADR-0006](adr/0006-openobserve-traces-metrics-backend.md)):

- J1, trace by request: `SELECT * FROM "default" WHERE http_request_id = '<id>'`, then `SELECT _timestamp, operation_name, span_status, duration FROM "default" WHERE trace_id = '<trace id>'` for the tree (`_timestamp` selectable, verified on v1.1.2)
- J2, slow answers: `SELECT trace_id, duration FROM "default" WHERE operation_name = 'v1.answer' AND duration > 500000 ORDER BY duration DESC LIMIT 5` (`duration` in microseconds)
- J3, server errors: `SELECT trace_id FROM "default" WHERE span_status = 'ERROR' LIMIT 5`

These are the qualification trial queries, run against OpenObserve v1.0.4 (J1 100 of
100, J2 70 slow answers; J3 returned ERROR spans, but its equality with ground
truth is unverified: no 5xx occurred, see the
[trial record](records/2026-10-23-openobserve-oss-qualification.md)). Add
`service_name = 'mainframe-rag-agent'` to scope them; `scripts/trace_arrival.py`
filters on it. A re-qualification re-ran them on v1.1.2 with identical results (J2 70=70) and verified the span fields `reference_parent_span_id`, `span_id`, `rag_stream_aborted` and `_timestamp`.
`tests/test_metric_contract.py` pins this whole map in CI:
instrument names/units/label keys, bucket boundaries, and that every
`rag_*` name and label key in the PromQL file exists on the wire shape.
