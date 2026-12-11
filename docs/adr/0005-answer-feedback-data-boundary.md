# ADR-0005: Answer feedback data boundary (content only in the feedback store)

- **Status:** accepted (maintainer, 2026-10-17)
- **Context:** console answer feedback needs question and answer text,
  ratings and a telemetry snapshot for quality analysis. Telemetry backends
  were the obvious place to put it, and a ClickHouse-backed single pane
  made that tempting. But the telemetry privacy rule OBS-1A (operational
  telemetry never holds question, answer or excerpt text; see
  [observability](../observability.md)) deliberately removed content from telemetry,
  and the platform team offers Crunchy Postgres while our serving credentials
  are read-only.
- **Decision:** question, answer and comment text live **only** in a dedicated
  feedback store, SQLite owned by one service process on its own RWO block PVC
  with a 180-day retention window (`FEEDBACK_RETENTION_DAYS`) enforced by an
  explicit purge (scheduled in-process by the service; nothing deletes implicitly). Telemetry (metrics, traces, logs) never holds content;
  `request_id` is the only join key. Ratings surface as bounded-label metrics
  plus a periodic report from a read-only export of the store.
  *(Amendment, ADR-0007, accepted 2026-10-24: while Open WebUI is enabled, its chat
  history may also hold question, answer and excerpt text as user session
  state, not quality records, under ADR-0007's storage and retention rules.)*
  *(Amendment, [ADR-0010](0010-team-tools-on-open-webui.md), accepted
  2026-11-02: that chat history may also hold tool output returned in
  Team-model chats, under the same rules.)*
  *(Amendment, [ADR-0012](0012-zos-dataset-read-pilot.md), accepted 2026-12-09: it may
  also hold z/OS pilot observations from Docs-model chats, under the same
  rules; observation-bearing turns are suppressed from answer-record writes
  and omit the answer reference, so the feedback store never holds them while
  manual-only turns keep recording normally.)*
  *(Amendment, [ADR-0012](0012-zos-dataset-read-pilot.md), maintainer decision
  2026-12-10: a person may carry a state-of-play draft from a chat to the site
  repository; the product writes nothing there.)*
  *(Amendment, [ADR-0020](0020-scheduled-site-evaluation.md), proposed; as
  built, awaiting the maintainer's decision: the scheduled site evaluation
  keeps generated evaluation questions on its own claim. The reasoning model
  writes them from stored manual passages; none is taken from a user, a chat
  or this store, so they are not feedback content and the rule against
  append-only files for feedback content is unchanged. That claim holds no
  answer and no excerpt text, and the evaluation's records are text-free.
  Feedback content stays out of evaluation.)*
  *(Amendment, [ADR-0017](0017-tool-directed-research.md) C9: Docs-model chats
  may also hold Splunk and GitLab observations; answer records are suppressed
  for them.)*
- **Consequences / rules:**
  - No observability backend choice (the SigNoz/ClickHouse or OpenObserve
    qualification) may ingest question, answer, excerpt or
    comment text. Using content for analytics means exporting from the feedback
    store under its own access control.
  - Records carry their own telemetry snapshot, so quality analysis survives
    trace expiry (14 days, ADR-0002) without raising trace retention.
  - **Single writer, best effort:** agents never write SQLite directly. A
    feedback-service outage drops records (counted) and makes ratings
    unavailable, but never affects answers.
  - **One rating per answer;** re-rating replaces it (idempotent submission).
  - The store keeps a narrow interface and portable SQL. Moving to the
    platform's Postgres needs a new ADR and is triggered by an availability
    requirement for feedback, multiple writers, live concurrent analytics, or a
    platform mandate.
  - Not adopted: content in SigNoz or ClickHouse, content in Qdrant (it would
    need write credentials on the serving path), and append-only files.
- **Amends (maintainer decision, 2026-10-17):** with `FEEDBACK_ENABLED`
  (default off) the agent originates exactly two kinds of stored-data write,
  both to the feedback service and nowhere else (never the corpus or Qdrant,
  never a source system). Its other outbound calls never carry feedback
  ratings or comments: the model gateway call is unchanged (it carries the
  question and returns the answer, as before), and OTLP telemetry gains only the
  bounded-label feedback counters (`rag.feedback.ratings`,
  `rag.feedback.records`; no text, no ids):
  1. **Answer records, outbound from the answer, chat and console routes**
     (never `/v1/search`). On every
     finalized answer of `/v1/answer`, `/v1/chat` (with `/v1/chat/completions`),
     `/ui/chat` and their streams, the agent sends one record carrying the
     question, answer, script, citations, supplied-evidence citations and a
     scalar telemetry snapshot. No rating is needed. This is the content flow
     this ADR exists for, best effort and off the answer's critical path.
  2. **Ratings, inbound on two new console routes.** `/ui/feedback` and
     `/ui/feedback/form` forward a bounded rating (vocabulary codes plus a
     comment of at most 2000 characters) for an already recorded answer.

  The amendments are:
  - **ADR-0003, agent-surface clause.** The agent's POST set adds the two
    rating routes. No PUT/PATCH/DELETE and no `fetch_live` reference still
    hold, and `tests/test_mcp_agent.py` pins the exact POST set. The answer,
    chat and console routes gain the outbound answer-record write above, but
    no new inbound operation; `/v1/search` is unchanged.
  - **ADR-0004, non-goal 2, scoped.** The feedback service is a separate
    single-replica deployment that the agent calls over ClusterIP. It
    is not a Backend-for-Frontend, serves no UI, and runs no process alongside
    the agent.
  - **ADR-0004, non-goal 3, scoped.** Console question and answer text is
    stored server-side, as quality records in the feedback store, for every
    finalized console answer while feedback is enabled. That is not session state: the
    console never reads it back, and dialogue history, incidents and
    preferences stay in browser `localStorage`. The agent pod keeps no
    persistent volume and no database; its existing non-persistent mounts
    (the `/tmp` emptyDir, CA, TLS and OAuth volumes) are unchanged.
- **Amends (maintainer decision, 2026-10-18):** the feedback service is
  deployed by the application chart as the single-replica StatefulSet
  `rag-feedback` on a kept standalone RWO claim, default off. Its purge is
  scheduled in-process by the service (first attempt 30 s after start, then every
  24 h; `wal_truncated: false` and errors are retried, never success); the
  authenticated `POST /v1/purge` remains the manual action. Its network boundary
  is its own ingress NetworkPolicy admitting agent pods only (monitoring only
  with metrics, still bearer-protected) plus the operator-created bearer token,
  so enabling it without the agent NetworkPolicy is refused. Disabling it keeps
  the claim and its content, unpurged until the operator deletes the claim.
  Rater attribution stays deferred (**D5**, the 2026-10-18 decision deferring rater
  attribution: ratings are stored with no rater identity).
- **Amended by [ADR-0018](0018-retire-operator-console.md) (accepted 2026-12-03):**
  the console is retired. When its removal ships, `/ui/chat` stops sending
  answer records, `/ui/feedback` and `/ui/feedback/form` are removed and
  `POST /v1/feedback` is the only rating route, with its body, codes and
  store call unchanged. The stored endpoint value `console` stays valid for
  records written before the removal. The ADR-0004 scoping notes above lapse
  with ADR-0004; the agent pod still keeps no persistent volume or database.
- **Amends (accepted, maintainer 2026-11-16): Open WebUI ratings.**
  A third inbound rating route, `POST /v1/feedback`, takes the same bounded
  rating as `/ui/feedback` with the same validation, fixed codes and store call.
  It does not depend on the console (`UI_ENABLED`), so it is UI-agnostic. Open
  WebUI's repository rating Action (ADR-0007 V2) posts to it without a
  credential, the same way the docs Pipe calls `/v1/chat`. The ADR-0003 POST
  set gains this route. The rating and its reason are stored only by the
  feedback service. The answer reference (the agent request id) is also shown
  in the Open WebUI message, so Open WebUI's chat history (ADR-0007 S2/S3)
  holds it next to the chat owner: an operator with database access can join
  a rating to an Open WebUI user through it. That is a de facto attribution
  path, and accepting it is part of this decision (residual, maintainer
  2026-11-16: the visible reference line stays). Ratings are unauthenticated,
  like the console's: a user who knows an answer's request id, for example by
  editing a message's reference line, can replace that answer's rating
  (residual, accepted with the same decision). Open WebUI's own message ratings and
  evaluations stay off (`ENABLE_MESSAGE_RATING=false`, `/api/v1/evaluations`
  blocked at the proxy). The Action writes nothing to Open WebUI's database.
  Rater attribution stays deferred (D5): the agent port cannot prove a
  user identity that Open WebUI asserts, so neither route accepts one.
