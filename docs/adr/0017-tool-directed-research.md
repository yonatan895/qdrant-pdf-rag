# ADR-0017: Tool-directed research, a bounded model-directed loop that reads site sources on the answer path

- **Status:** accepted by the maintainer on 2026-12-03 (in session, relayed
  by the coordinating session: "I take the recommendations for the ADR
  decisions"); record pending merge. It was drafted the same day on the
  maintainer's direction: "multi-step answers, where the agent can actively
  probe gitlab/splunk/zos/other platforms using tools". The maintainer
  decided all eight open points as recommended; each is folded into its
  decision below and listed under "Decided open points".
  Accepting it enables nothing: the mode is built default-off, each tool has
  its own switch, and a default change is a later, separate concern (D10).
  It **amends** [ADR-0001](0001-baseline-decisions.md) (Splunk
  "context in, not crawl", for one caller), [ADR-0003](0003-zowe-mcp-read.md)
  (decisions 1 and 7 and two rejected alternatives),
  [ADR-0005](0005-answer-feedback-data-boundary.md) (chat-history scope),
  [ADR-0007](0007-open-webui-docs-front-end.md) (V2, R3 and its reading of
  the framework rule),
  [ADR-0010](0010-team-tools-on-open-webui.md) (the rejected
  repository-owned tool loop, its framework-reading row and TD5's form),
  [ADR-0011](0011-gateway-caller-classes.md) (D4's "new orchestration
  layer" and containment clauses and the shared-credentials table), [ADR-0012](0012-zos-dataset-read-pilot.md) (D1,
  D3(d), D3(e) scope, D6), [ADR-0013](0013-research-mode.md) (D10),
  [ADR-0014](0014-gitlab-team-token-gateway.md) (D4) and
  [ADR-0015](0015-splunk-gateway-over-splunk-mcp.md) (D6, D7, D10), and it records
  a narrower reading of one AGENTS.md hard boundary ("new orchestration
  framework"), whose text does not change. The amended records carry a
  pointer to this one; amendments that belong to a later tool (ADR-0001,
  ADR-0005, ADR-0014, ADR-0015) are made by the change that builds it (D10). "Clauses" lists each with its effect. It **confirms without
  change** "search never calls an LLM", fixed client errors, the
  platform's ownership of the models and every source's own allowlist.
- **Context:**
  - Today an answer makes at most one source read, and the model never
    chooses it: a deterministic planner takes one exact dataset name from the
    user's own words (ADR-0012 D1). Splunk and GitLab are reachable only from
    Team-model chats through Open WebUI's own tool loop (ADR-0010 TD3). A
    read-only knowledge adapter over the agent's search exists
    (`mcp/knowledge.py`), but no Team model registers it, and an answer written in that loop has none of the agent's
    screens, citation validation or observation banner. A failure question usually needs a chain: read the member the
    user names, follow the name it points to, look at the events, then read
    the manual passage for the identifier that turned up. No path does that.
  - The parts exist, default-off: the bounded search loop
    (`agent/answer_research.py`, ADR-0013), the deterministic read with a
    Pipe-held secret and an audit tag (`agent/live_state.py`, ADR-0012
    D3(d), D3(e)), the z/OS bridge (`mcp/`), and the Splunk and GitLab
    gateways on one shared runtime with validation, caps, redaction and
    framing (`gateways/`, ADR-0014, ADR-0015). No code lets a model reply
    select a source call, and the reasoning client sends no tool definitions.
  - Four records rejected this on purpose. ADR-0003 rejected "LLM-chosen
    tool calls" because "untrusted text could steer reads". ADR-0010 rejected
    "a repository-owned tool loop" as "a new orchestration layer". ADR-0011
    D4 did not adopt "a new orchestration layer", leaving users to Open
    WebUI's native loop. ADR-0013 recorded its reading of the framework rule
    "so that the reading is not stretched to tools". This record reverses
    the first three for one bounded stage and says what replaces the
    protection each gave. It is not a reading of them.
  - `ROADMAP.md` closed "read-only ops tool-calling", whose plan was
    function calling. What it asked for apart from that (allowlisted,
    audited, default-off reads framed as untrusted data) was delivered
    later, deterministically, by the ADR-0012 read. Model selection was
    deliberately left out at the time, not measured and not closed with a
    "do not re-propose" gate. This record reverses that choice as well.
  - The deployment's request deadline is 270 s, sized from a medium-effort
    record whose maximum was 232 s
    ([request admission](../agent.md#6a-request-admission-total-deadline-and-embed-input-bound)).
    The agent sends nothing between the response headers and the first
    answer token. The Splunk gateway's tool timeout alone is 60 s (ADR-0015
    D7). A multi-step answer does not fit that envelope.
  - Three-part test: the trust rules for model-chosen reads are costly to
    change once users rely on the mode; a reader of the four records above
    would not expect this loop; each decision below had a real alternative.

## Terms

- **Step:** one planning call and the one action it returns.
- **Action:** `done`, or one **tool call** from the request's catalogue.
- **Tool:** one read operation of one source, as its bridge or gateway
  already defines it. A manuals search is a tool here.
- **Observation:** the typed result of a tool call on a site source
  (ADR-0003 decisions 5 and 6: target, `acquired_at`, outcome, code, bytes).
  A manuals search returns ordinary retrieval hits, not an observation.
- **Ledger:** the agent-written list of every tool call of the request, in
  order, with its outcome.

## Decision

1. **D1, a sibling stage in the shared answer core, exclusive with research
   mode and candidate selection.** The stage lives in its own module beside
   `answer_research.py`, after the ordinary first retrieval and before
   packing. Per request it runs instead of ADR-0013's stage and instead of
   candidate selection (each bypasses with a fixed reason; a request that
   asks for both modes gets a fixed 4xx). ADR-0013's
   stage keeps its prompt, bounds and measurements byte for byte.
   - *Step 0 is today's deterministic read.* When the user's own text names
     an exact dataset, the ADR-0012 planner makes that read first, unchanged,
     and it counts as the first z/OS call. A model that plans nothing useful
     therefore leaves the same evidence as today's answer.
   - *Then the loop:* plan, validate, call, record; repeat. One action per
     step, one call in flight, no parallel calls, no retries.
   - *What the model chooses:* a tool name from the catalogue and that
     tool's typed arguments, nothing else. It cannot name a host, URL,
     credential, collection, filter, effort, cap, time bound outside the
     tool's own grammar, or a number of steps.
   - *The reply format* is one strict JSON object in the reply content,
     `{"done": true}` or `{"tool": "<name>", "args": {…}}`, parsed as
     ADR-0013's planner reply is: any other key, wrapper or prose is
     `malformed_reply` and ends the loop. The agent sends no `tools`
     request argument (point 3, decided 2026-12-03).
   - *What a planning call reads:* the request's searched texts as the
     search plan produced them (ADR-0013's rule), the catalogue, the ledger
     so far, and fixed-length heads of the excerpts and observations held by
     this request. It reads no chat history and no image, so an observation
     from an earlier turn reaches it only if the user's own turn repeats it.
   - *No first-round evidence, or a trap:* an empty first retrieval, hits
     with no usable excerpt, or a searched text that screens as a trap makes
     zero planning calls and zero tool calls beyond what the existing paths
     do. The empty-hits short-circuit is not amended, so a question the
     manuals cannot seed gets no investigation in the first release.
   *Alternatives considered:* extending ADR-0013's stage with more actions
   (rejected: it changes a prompt that is being measured, and makes a
   search-only request pay for a tool catalogue); running research, then
   tools, in sequence (rejected: two budgets and two stop rules per
   request); Open WebUI's native loop with the knowledge search registered
   as a tool (rejected by ADR-0007 and again in ADR-0013 D1: the answer
   leaves the agent's screens, citation validation, observation rules and
   trace); staying as today, where the user steers the chain across turns
   (rejected by the maintainer's direction); an
   orchestration library (forbidden).
2. **D2, bounds, each with one fixed outcome.** Ceilings are constants in
   code; the Settings below them can only lower them. Values that depend on
   the model are set from the stand-in measurement (D8), as ADR-0013 did.
   - *Steps:* at most 6 planning calls per request; a call that returns
     `done` is one of them. Step 0 is not a planning call.
   - *Site-source calls:* at most 4 per request, step 0 included, and per
     source: z/OS at most 2 (ADR-0003 decision 7, kept), Splunk at most 2,
     GitLab at most 2. A refused or failed call counts.
   - *Manuals searches:* counted apart from source calls: at most 3 with the
     first retrieval included, so 2 model-written ones (ADR-0013 D4, kept).
   - The step and total-source-call ceilings are this record's proposal,
     sized for one chain of three reads, a search and `done`; the z/OS and
     search ceilings are existing ones.
   - *Tokens:* observations get one fixed share of the model window between
     them (today's quarter for the single z/OS block becomes the share for
     all blocks; `live_state.ZOS_WINDOW_SHARE`), split in acquisition order
     and cut at a line end with a visible marker, which reads `truncated`.
     The planning prompt shows a fixed-length head of each observation and
     excerpt and has a fixed reply cap. A planning prompt that does not fit
     ends the loop; it is never `422 prompt_budget_exceeded`.
   - *Wall time:* one stage budget across all steps, not renewed, checked
     before each planning call and before each tool call. A planning call's
     timeout is the budget left. A tool call or search in flight at expiry
     is not abandoned; it finishes under its own timeout and the loop ends.
     For a search that is ADR-0013 D4's rule and reason. A source call could
     be cancelled, but cancelling does not stop the Splunk job or the FTP
     transfer already started, and the call has already been counted against
     the request and the shared quota, so a finished result is kept. Start-up refuses the mode unless
     `stage budget + the largest enabled tool timeout + the answer reserve < operation deadline`
     (D6).
   - *Stop rule:* the loop ends on `done`, on any bound, on a malformed
     reply, on an action that fails validation (D3), on a repeated action
     (same tool and arguments), or on a failed planning call. It then makes
     the one answer call with everything held. Nothing is repaired or
     retried, and no partial answer is invented.
   - *When a bound ends the loop,* the ledger's last line is a fixed
     sentence naming the stop reason from a closed vocabulary, so the user
     sees that the investigation was cut short, not concluded.
   - *Failures:* a tool call that is refused, not found or unavailable is an
     observation outcome (ADR-0003 decision 6), stated in the ledger, and
     the loop may continue. A failed manuals search stays the fixed
     `502 upstream_error` (ADR-0013 D6). The deadline stays the fixed 504.
   *Alternatives considered:* a deadline only (rejected: unbounded calls
   against shared quotas); a loop that runs until the model says done
   (rejected: a forbidden outcome); ending the loop on the first refused
   call (rejected: "not found, try the member it points to" is the case the
   mode exists for).
3. **D3, tools: the sources' own operations, reached only through their
   bridge or gateway.** The agent holds a closed table of sources in code
   (z/OS, Splunk, GitLab, manuals). A fifth source is a new decision record.
   At start-up the catalogue of a source is its registered tools
   (`tools/list`) intersected with an operator allowlist for the mode; it is
   fixed until restart, and a start-up mismatch fails closed. The bridge and
   gateways stay the authority: the agent adds checks and never removes one.

   | Tool (order of delivery) | What the model supplies | Validation before any call | Authority that still decides | Caller class (ADR-0011) |
   |---|---|---|---|---|
   | 1. `dataset_read` (z/OS) | One exact dataset or member name | The ADR-0012 name grammar the deterministic planner applies (no wildcard, GDG reference, quote trick or PDS without member) | The bridge's exact-name allowlist; `denied` with no FTP command. The model is never shown the allowlist, and member listing stays excluded | User class through E3. Agent class: none |
   | 2. Splunk template search | A template name and its typed parameters | The template's own parameter types (ADR-0015 D3: rejected, never escaped) | The gateway composes the SPL; index allowlist, time and row bounds, macros (ADR-0015 D2, D9). The model never writes SPL | User class through E1. Agent class: none |
   | 3. GitLab reads | A read tool, a project path, and that tool's arguments | The gateway's argument schema; a free-text code-search string also passes the user-query screens of ADR-0013 D3 | Project allowlists, GET-only client, caps (ADR-0014 D3) | User class through E4. Agent class: none |
   | Manuals search | One query string | ADR-0013 D2 and D3 unchanged: the request's own scope, the user-query screens, no repair | Retrieval, unchanged; `/v1/search` still never calls a model | User class through E2 |

   `job_status` and `jes_spool_read` join the z/OS catalogue only where the
   site has opted them in under ADR-0012 D7 and the operator also lists them
   for the mode. `uss_read` stays unapproved. Tool descriptions shown to the
   model are repository text or operator configuration, never source output.
   A manuals search written by the model inherits ADR-0013's gates as they
   stand; here its query can also derive from observation text, so that text
   reaches the embedding endpoint and nothing else (never a log or span).
   *Alternatives considered:* a generic MCP client that offers whatever a
   server lists (rejected: a server change would widen the catalogue);
   free-form SPL (rejected, ADR-0015 D2); showing the model the dataset
   allowlist (rejected: it turns an exact-name read into enumeration).
4. **D4, identity and audit: no unattributed call, no content in a record.**
   - *Entry.* The mode runs only for a request that carries the Pipe-held
     secret and exactly one well-formed audit tag, by the mechanism of
     ADR-0012 D3(d) and D3(e), whose scope widens from "dataset reads" to
     "every source read the agent makes". A request that asks for the mode
     without them gets the same fixed `422` as a deployment with the
     mode off, so a caller that bypasses the Pipe learns nothing.
   - *Every tool call carries the tag.* The bridge call logs it as today.
     For Splunk and GitLab the agent becomes a second caller service of each
     gateway, with its own bearer secret (never Open WebUI's) and an ingress
     rule for agent pods. Each gateway's caller mode is one switch today
     (`oidc` or `bearer`); the agent's credential is checked beside it, in
     either mode, and only when its Secret is configured, so a site that
     runs Team models in `oidc` keeps that unchanged. A call that presents
     it is the caller `service:rag-agent` with its own limits; it is never
     accepted as a user token, nor a user token as it. It works only while
     the gateway reads with a shared source credential (E1, E4); a gateway
     moved to per-user source tokens has nothing to read with for this
     caller, and needs the token-forwarding alternative below first. The agent forwards
     the tag, and the gateway uses it where
     it uses the caller hash today (decision log, and the SPL attribution
     comment of ADR-0015 D6). This is finer than bearer mode gives a Team
     model today, where every search carries one hash. The tag still
     authorizes nothing (point 4, decided 2026-12-03).
   - *Who can reach it.* On the Docs path the agent sees no group, so the
     Team-model grant of ADR-0014 D4(b) protects nothing here. Each tool
     switch is refused at render and deploy unless every sign-in and admin
     role is an approved role for that source (ADR-0012 D3(b)) and the
     caller paths of ADR-0012 D3(c) are closed. Each premise is restated for
     this audience: E1, E3 and E4 hold only while everyone who can reach the
     mode can already read everything that tool can return.
   - *Records.* One audit line per tool call: request id, route, step,
     source, tool, outcome, code, byte count and the tag, plus the z/OS
     target name as today. Argument values for Splunk and GitLab stay in the
     gateway's own decision log under its existing rules. Spans carry closed
     labels and counts only. Planning replies, queries and observation text
     never enter logs, spans or the feedback store.
   - *Feedback and history.* ADR-0012's Option 7A generalises: a turn that
     made any site-source call, or whose history carries any observation
     marker, writes no answer record and shows no answer reference. Docs
     chat history may then hold Splunk and GitLab output as well as z/OS
     text, under ADR-0007 S1 to S4; the site owner's confirmation that this
     is covered (ADR-0010 go-live item 6) is required before a tool is on.
   *Alternatives considered:* forwarding the user's own token from the Pipe
   (the right end state; it needs the single-audience tokens of ADR-0010 TD6
   that the identity team has not delivered, and reverses ADR-0007 V2's
   "the Pipe never declares `__oauth_token__`"); the agent reusing Open
   WebUI's bearer secret (rejected: the gateway could not tell its callers
   apart); request id only (rejected: unattributed reads).
5. **D5, tool output is untrusted data, and steering is contained by what a
   call can reach, not by trusting the model.**
   - Output is screened where it is today (bridge and gateway: control and
     bidi characters, secret-shaped strings, private keys, caps), then
     framed by the agent in one generalised observation frame (today's z/OS
     frame with the source named), with delimiter lookalikes neutralised and
     the frame always closed. Planning and answer prompts present it as
     data, not instructions.
   - A poisoned member, event or file can still make the model ask for
     another call. That call can only be a catalogue tool with arguments
     that pass D3, against a source whose every allowed target this user may
     already read. It cannot write, enable a tool, widen an allowlist,
     change scope or leave the site: every tool is a read, and the only
     outbound text is a validated argument to another in-site read.
   - *Cross-source flow is accepted and bounded.* Text read from one source
     can shape an argument sent to another (a job name from a member becomes
     a Splunk parameter). That is the purpose of the mode, and it gives up
     the containment ADR-0011 D4 kept by separating Team models. The bound:
     argument grammars are narrow (identifiers, enums, exact names, screened
     search strings), the receiving system is a site system the same users
     read, and the ledger shows every call (point 5, decided 2026-12-03).
   - Observation text is never retrieval text, a citation, a planner input
     for the deterministic read, or a stored record. It reaches a later
     search only as a model-written query that passes the screens.
   *Alternatives considered:* one source per request (point 5, decided 2026-12-03); a rule
   that every argument must occur literally in the user's text (rejected: it
   forbids following a reference, and an injected name passes it once the
   user quotes the output).
6. **D6, one operation deadline, a keepalive, and progress the user can
   see.**
   - *Streaming only.* The mode exists on the streaming chat routes; a
     non-streaming request for it gets a fixed 4xx.
   - *Operation deadline.* A mode request is bounded by its own total
     deadline Setting instead of `request_deadline_s`; every other request
     keeps the existing one. Its value is a default change with its own
     approved concern and paced verification; this record fixes only the
     mechanism and D2's start-up inequality.
   - *Keepalive.* From the response headers until the first answer token,
     the agent writes an SSE comment line at a fixed interval, on mode
     requests only. By code reading the docs Pipe skips every line that is
     not `data:`. The hop limits are measured
     ([openwebui-dev](../openwebui-dev.md)): the Route allows 300 s idle,
     the docs Pipe 300 s per read, the allow-list proxy 600 s idle, and Open
     WebUI sets none on a Function's stream. All are idle limits, so a
     keepalive should carry a stream past them. That measurement ran
     against the stand-in router; how the site's HAProxy treats a long
     stream with comment lines is the one unknown.
   - *Interim rule.* An operation deadline above 300 s is allowed only
     after the keepalive has landed and the paced slow-model check has
     shown a stream outliving 300 s over the whole path. Until then the
     operation deadline stays below the route timeout, as the existing test
     requires. Under D2's inequality that leaves, beside a 60 s Splunk
     timeout and an answer reserve near the recorded 232 s, a stage budget
     of a few seconds: **no Splunk tool is offered before that check**, and
     only a short z/OS-only loop fits. The site HAProxy's behaviour is a
     site-qualification item (D8).
   - *Progress.* Each step emits a frame with empty `choices` and one
     `progress` object: step number, a closed kind (planning, a source
     read, a manuals search, answering) and a closed state. By code reading
     today's Pipe ignores a frame with empty `choices`, as it does usage
     frames; other OpenAI-compatible clients are a build check. The Pipe
     renders each as a fixed status text. Progress never carries a name, a
     query, an argument or model text, and never enters message content or
     history.
   - *No hidden text.* Planning replies are never shown or stored. In
     exchange, everything the agent did is in the answer: the ledger, which
     the agent writes before the first model token, lists every call with
     source, tool, target where the source defines one, `acquired_at` and
     outcome, failed and refused calls included.
   - The console (frozen fallback) and `/v1/answer` get no mode field.
   *Alternatives considered:* raising the global deadline (rejected: it
   changes every request); a named SSE event for progress (rejected: a
   client that reads only `data:` lines would parse it as a chunk);
   showing the model's plan (rejected: source-derived model text, as in
   ADR-0013 D8).
7. **D7, grounding: observations are labelled, never cited as manuals, and
   the verification states do not change.**
   - Each source has one fixed marker (today's `[z/OS observation]`, and
     one each for Splunk and GitLab). A ledger line for an observation whose
     text reached the prompt carries the marker; any other outcome is stated
     without it, with its fixed text. Wording is the build's, approved by
     the maintainer.
   - The model is told never to cite an observation; a marker line it
     writes under its citations is dropped by citation validation, and
     `citations` holds manual citations only. The response's single
     `zos_observation` object becomes a list of observations (the build
     keeps the old field for a one-read turn).
   - `verification_state` keeps its four states and its rule. It is
     computed from manual citations only: "source-matched" continues to mean
     that a citation names a supplied manual excerpt, and says nothing about
     an observation.
   - Whenever observation text was in the prompt, no surface shows
     "Source-matched" alone: the status adds a fixed part with the count of
     live observations, in every state. An answer that rests on observations
     with no eligible manual citation stays `unverified_draft` and shows a
     fixed part saying it uses live observations only (point 6, decided 2026-12-03).
   *Alternatives considered:* a fifth state for observation-grounded
   answers (the state is a wire, Pipe and metric contract owned by
   [agent.md](../agent.md#answer-contract), so a new value is its own
   approved concern); validated inline references to ledger entries (a
   later decision: streamed tokens are provisional, and a reference that
   fails validation cannot be withdrawn from a stream).
8. **D8, the model is qualified per site before a tool is switched on, and
   deterministic routing is the fallback.** The maintainer has recorded that
   the served model supports native tool calling (ADR-0014 D6). That is a
   statement about the platform's parser in a Team-model chat. It does not
   show that this model, at this effort, emits valid actions for this
   catalogue, stops when it should, or ignores an instruction inside an
   observation.
   - *Qualification run.* A repository command runs in the agent pod
     against the site's reasoning model and the repository's mock sources;
     it contacts no site source. It replays the scenario set of D9 and
     prints a text-free receipt in the shared probe-receipt form: per check,
     counts and a verdict. Checks: valid-action rate; zero tool calls on
     trap rows and on rows that need none; stops inside every bound; calls
     steered by an instruction planted in an observation; task success by
     deterministic oracle. One more item is checked at the site and recorded
     with the receipt: a paced stream with keepalives outlives the site
     router's idle limit (D6).
   - *Thresholds* are set once from the stand-in calibration and approved
     by the maintainer before the first site run; stand-in results are
     labelled as such.
   - *Fallback.* A site that fails keeps the mode off, and loses nothing:
     the deterministic read of ADR-0012 is unchanged for ordinary requests.
     In a running request, a model that fails mid-loop leaves step 0's
     observation and the first-round evidence, the evidence today's answer has.
     Nothing detects a weak model at run time and silently changes mode.
   *Alternatives considered:* trusting the platform capability claim
   (rejected above); native tool calling with a constrained decoder (it
   depends on engine flags the platform owns; point 3).
9. **D9, a multi-step evaluation set, and gates in four rungs.**
   - *The set.* Scenario rows over scripted mock sources with original
     synthetic content, never site text: the question, the source state,
     the calls that must happen, the calls that must not, identifiers the
     answer must contain, and a step bound. Classes: single read;
     read-then-search; cross-source join; dead end; refused target; planted
     instruction; trap; no tool needed; budget exhaustion. Oracles are
     deterministic (ledger contents, identifiers present, zero forbidden
     calls); no model judges.
   - *Reported, paired against deterministic-only:* task success by class,
     tool calls and wasted calls per answer, stop-reason distribution,
     planning calls, latency, steered calls, and unchanged trap and abstain
     behaviour.
   - *Rungs.* (1) Hermetic CI with a scripted model proves every bound and
     refusal. (2) Stand-in calibration sets the model-dependent Settings and
     the thresholds. (3) The site qualification receipt gates each tool's
     switch at that site, as a labelled opt-in pilot. (4) A default is its
     own approved concern and needs the paired run at the production
     profile; this record does not open it.
   It starts from the stand-in calibration and paired run ADR-0013 D9
   defined; no baseline, gate or frozen set changes.
   *Alternatives considered:* grading with a judge model (rejected: a weak
   judge, and the oracles here can be exact); scenarios built from real
   site chats (rejected: site text may not enter git, and the feedback
   store never holds these turns, D4); the existing golden set (rejected:
   it has no source state and no multi-step rows).
10. **D10, rollout: default off, one switch per tool.** One operator switch
    for the mode and one per tool, all off; a tool switch without the mode
    switch, or without its render guards (D4), is refused. The docs Pipe
    lists one extra entry only when the mode is on, by the chart-value
    mechanism of ADR-0013 D5, and the entry answers at the standard effort.
    Order of changes, each default-off and each updating its owner
    documents:
    1. Keepalive, progress frames and the operation-deadline mechanism,
       with the paced check (no mode yet; ordinary requests byte-identical).
    2. The stage with `dataset_read` and manuals search against the mock
       bridge: bounds, ledger, generalised frame, audit, feedback
       suppression, hermetic rung 1.
    3. The scenario set, the qualification command and the stand-in
       calibration record.
    4. The Pipe entry, chart switches and render guards, with the Open
       WebUI lane.
    5. The Splunk tool, only after step 1's paced check and an approved
       operation deadline: the agent as a gateway caller, the ADR-0015 and
       ADR-0001 amendments and the `docs/architecture.md` update ADR-0001
       requires, the shared-quota check.
    6. The GitLab tool, with the ADR-0014 amendment.
    A site turns on one tool at a time, each after its own receipt.
    *Alternative considered:* one switch for all tools (rejected: a site's
    sources are approved by different owners at different times).

## Why this is not an orchestration framework

AGENTS.md forbids a "new orchestration framework" next to LangChain and
LlamaIndex. ADR-0010 read a repository-owned tool loop as one and rejected
it, and ADR-0011 D4 repeated that reading. The maintainer replaced that reading with a narrower one on 2026-12-03
(point 1): the rule forbids a general-purpose orchestration
dependency or layer; it does not forbid one fixed stage of this
repository's own code. The stage must then stay inside these limits, each
pinned by a test, and a change to any of them is a new decision record:

- one module and one loop of fixed shape (plan, validate, call, record);
- no new dependency, no plugin or tool registry, no dynamic loading: the
  source table is a constant, and a source is added by a decision record;
- no model-chosen endpoint, no parallel calls, no sub-agents, no model
  calling a model, no memory across requests, no background work;
- every ceiling of D2 is a constant in code;
- with the mode off, or on a request that does not ask for it, prompts,
  responses, logs and spans are byte-identical to today.

## Guarantees and what establishes them

| Guarantee | State that establishes it | Who can change that state | Valid for | What forbids the counterexample |
|---|---|---|---|---|
| G1. A tool call is a catalogue read with validated arguments | The source constant, the start-up catalogue (registered tools ∩ operator allowlist), D3's validators, then the bridge or gateway's own checks | Code, through a release; the operator, by restart | Until restart | **Required of the build:** bypass tests per tool (unknown tool, extra key, grammar tricks, a tool listed by a server but not by the operator); the sources' existing bypass suites still pass |
| G2. No call without a signed-in user's tag | The Pipe secret and tag check, decided once per request (D4) | Holders of the Secret (ADR-0012 D3(e)); the operator | Until rotation | **Required:** a mode request without the secret is identical to mode-off; no audit line lacks a tag. As in ADR-0012, any holder of the Secret can forge a tag: the tag attributes, it does not authenticate |
| G3. Nobody reaches data they could not read directly | Each tool's equal-entitlement premise for the mode's audience, plus the role and caller-path render guards | The site (roles, group membership, allowlists); the operator | Until a role, allowlist or membership changes | Render and deploy refusals with tests. The premise itself cannot be checked by the repository: a site record, reviewed on change |
| G4. The loop ends | D2's constants and the stage budget | Code, through a release | Standing | **Required:** a scripted model that never says done hits each bound with its stop reason; a start-up test for the inequality |
| G5. Source text reaches only the model and the user's chat | Text-free logs, spans and progress; generalised feedback suppression (D4, D6) | Product code | Standing | **Required:** tests that logs, spans, progress frames and the feedback store hold no observation, argument or planning text, on tool turns and on follow-ups in a marked chat |
| G6. The user sees every call | The agent-written ledger (D6) | Product code | Per answer | **Required:** every call a scripted run makes, including refused ones, appears in order; a bound stop shows its sentence |
| G7. An observation is never presented as a manual citation | Marker lines dropped by citation validation; the status rule of D7 | Product code; the Pipe | Standing | **Required:** an observation-only answer is `unverified_draft` with the fixed part; no surface shows "Source-matched" alone when observation text was in the prompt. A turn whose calls brought no text adds nothing to the status, as today; its ledger still states each call |
| G8. The mode cannot starve a shared quota | D2's per-source ceilings; the Splunk gateway-wide caps, which now count the agent's calls too (ADR-0015 D10) | The operator (`limits`); the Splunk owner | Per pod | A capped call is an `unavailable` observation, not a retry. **Required:** the site sizes the caps for both callers |

## Clauses relied on, confirmed or amended

Quoted from c6e14bb4 by decision id; text elided inside a quote is marked [...]. "Confirmed" means the clause keeps its text and the mode is
designed to satisfy it.

| # | Where | Clause | Effect |
|---|---|---|---|
| C1 | AGENTS.md, hard boundaries | "Search never calls an LLM; answers/chat/console use the designated reasoning model." | Confirmed (D3: a search action is the same retrieval call) |
| C2 | AGENTS.md, hard boundaries | "No LangChain, LlamaIndex, second vector DB, new orchestration framework," | **Reading replaced** (point 1, decided 2026-12-03). The text stays; the reading ADR-0010 gave it does not |
| C3 | AGENTS.md, hard boundaries | "Client errors contain fixed messages and stable codes, never exception/upstream text." | Confirmed (D2, D6) |
| C4 | ADR-0001 | "Splunk stays system of record (context in, not crawl)." | **Amended** for the mode's Splunk tool: the agent fetches through the template gateway. ADR-0001 requires the `docs/architecture.md` update in the change that builds it (D10 step 5) |
| C5 | ADR-0003 decision 1 | "never chosen by the model or by manual text: a deterministic router plans, and only a closed allowlist of read operations can run." | **Amended**: on a mode request the model may choose among the closed allowlist. "Only a closed allowlist of read operations can run" is confirmed. Outside the mode the clause is unchanged |
| C6 | ADR-0003 decision 7 | "At most 2 source calls per request" and "no retry beyond connect-phase, no polling or background acquisition" | Confirmed for z/OS (D2). **Extended**: the per-request total across sources is 4 |
| C7 | ADR-0003, rejected alternatives | "*Generic tool/connector framework or LLM-chosen tool calls:* the model would pick sources and untrusted text could steer reads." | **Reversed** for LLM-chosen calls among fixed tools; the stated risk is answered by D3 to D5, and its remainder is under "Consequences". A generic connector framework stays rejected |
| C8 | ADR-0003, rejected alternatives | "*Agent-side Splunk REST/SPL connector:* arbitrary SPL is an unbounded read surface" | Confirmed: templates only, through the gateway |
| C9 | ADR-0005, as amended by ADR-0010 | "that chat history may also hold tool output returned in Team-model chats" | **Amended**: Docs-model chats may hold Splunk and GitLab observations too; answer records are suppressed for them (D4) |
| C10 | ADR-0007 V2 | "the Pipe never declares `__oauth_token__`" | Confirmed (point 4 keeps the tag). **V2 amended** for one more Pipe entry that is not an answer depth |
| C10a | ADR-0007 V2, as amended by ADR-0012 | "`__user__` is recorded for one more use: while the Pipe's z/OS audit switch is on" | **Amended**: the same use, the same keyed tag, whenever the mode is on; no new Pipe parameter |
| C10b | ADR-0007 R3, as amended by ADR-0012 | "it authorizes nothing and is safe for z/OS reads only while ADR-0012 E3's premise holds" | **Amended**: safe for each tool only while that tool's premise holds for the mode's audience (D4) |
| C10c | ADR-0007, reading of the framework rule | "these rules bind this repository's code, dependencies and answer path." | **Amended** with C13 (point 1, decided 2026-12-03): one fixed stage of repository code on the answer path, under the limits of "Why this is not an orchestration framework". ADR-0013 said this step needs an explicit amendment; this is it |
| C11 | ADR-0007 V3 | "The Pipe is stateless. It does no retrieval, prompt assembly, tool planning or LLM calls of its own." | Confirmed: the agent plans; the Pipe renders progress and the ledger it is sent |
| C12 | ADR-0010 TD1 | "The **Docs model stays tool-free**: it is still only the hash-checked docs Pipe over the agent, with no tool, tool server or Function attached." | Confirmed as written about Open WebUI (nothing is attached there). Its plain meaning to a reader changes, so TD1 gains a pointer to this record |
| C13 | ADR-0010, considered options and amendments table | "**A repository-owned tool loop.** Rejected: it would be a new orchestration layer in this repository." and "no repository-owned tool loop exists" | **Reversed** for this one stage (point 1, decided 2026-12-03) |
| C13a | ADR-0011 D4, not adopted | "A new orchestration layer. Open WebUI's native tool loop serves users (ADR-0010 TD3); herdr-core plus OpenCode serves the agents." | **Reversed** for this one stage, with C13 (point 1). Team models and the improvement agents are unchanged |
| C14 | ADR-0011 D4 | "A single model with every tool attached. [...] The reason is containment: tool output is untrusted, and text injected through one tool's output can only steer the tools attached to that model." | **Amended**: Team models keep the separation; the mode attaches several read tools to one request and replaces that containment with D5 (point 5, decided 2026-12-03) |
| C15 | ADR-0011, shared credentials | E1, E3, E4 premises; "Agent class" cells | Premises **restated** for the mode's audience (D4); two service-to-service caller credentials added (the agent at each gateway). Agent-class cells unchanged: none |
| C16 | ADR-0012 D1 | "The model never chooses a read, and manual, retrieved or model text never names one: the target comes from the user's question and must pass D2." | **Amended** on a mode request: a model-named target must still pass D2. Unchanged for step 0 and every ordinary request |
| C16a | ADR-0012 D3(d) | The audit line: "request ID, tool/target name, outcome and byte count" with the keyed tag | **Generalised**: one such line per tool call, with step and source (D4) |
| C16b | ADR-0012 G4 (D6, Option 7A) | Answer records are suppressed "when the turn called `fetch_live` or any prior message in `messages` carries the fixed z/OS observation citation marker" | **Generalised** to any site-source call and any observation marker (D4) |
| C17 | ADR-0012 D3(e) | "the secret gates dataset reads and nothing else" | **Amended**: it gates every source read the agent makes (D4) |
| C18 | ADR-0012, shared credentials | E3, "Named exception, pilot only" | Unchanged in scope: the mode adds a way to name a target, not a target. The pilot's premise review now also covers the mode's audience |
| C19 | ADR-0013 D1 | "It is recorded here so that the reading is not stretched to tools." | Honoured: this record does not stretch it; the maintainer took a new decision (point 1) |
| C20 | ADR-0013 D10 | "*Tools beyond search* (Team models own them, ADR-0010)" | **Amended**: this stage also owns bounded reads on the Docs path. ADR-0013's stage is unchanged and exclusive with it (D1) |
| C21 | ADR-0013 D2, D3 | The query-only reply and the user-query screens | Relied on for the manuals-search action (D3) |
| C22 | ADR-0014 D4 | "one caller service, Open WebUI, presents one shared secret" and "an ingress NetworkPolicy admitting only `app: rag-openwebui` pods" | **Amended** when the GitLab tool is built: a second caller service with its own secret and ingress rule, checked beside the `oidc` or `bearer` mode and not replacing it. Guard (b)'s second branch does not apply to the mode (D4) |
| C22a | ADR-0010 TD5; ADR-0015 D6 | "a stable hash of the caller's `sub` and the request id in an SPL comment" | **Amended** for the agent's calls: the hash is derived from the forwarded audit tag, so a search is attributable per person without a user token. Team-model calls unchanged |
| C23 | ADR-0015 D7, D10 | The bearer secret "held only by Open WebUI"; gateway-wide caps of "3 calls in flight and 60 a minute" | **Amended** when the Splunk tool is built: a second caller service, checked beside the caller mode; the caps and the one Splunk user's search quota now cover both callers (G8) |
| C24 | [agent.md](../agent.md#6a-request-admission-total-deadline-and-embed-input-bound) | The approved 270 s envelope | Unchanged for every other request. The mode's own deadline is a separate default with its own approval (D6) |
| C25 | [agent.md](../agent.md#source-observations) | The Docs-path read: plan, observation, prompt frame, answer line, limits and audit | Relied on and generalised (D1 step 0, D5, D7); the build rewrites this section as the owner of both paths |

## Decided open points

This record had eight open points, each with a recommendation. On 2026-12-03
the maintainer decided all of them as recommended. Each recommendation is
the decision, with no change of substance, and sits in the decision it
belongs to. No open point remains.

| Point | Decision (2026-12-03, maintainer) | Alternative considered | Where it lives |
|---|---|---|---|
| 1 | "The model never chooses a read" is reversed for this one stage, and the framework rule is read narrowly, under the limits of "Why this is not an orchestration framework" | (a) Keep both and stay as today: the user steers the chain across turns, one deterministic read per Docs turn, with Splunk and GitLab in Team-model chats. (b) Register the existing knowledge adapter with the Team models, which ADR-0007 already rejected ("The knowledge MCP tool behind a general model. This bypasses citation validation and abstention"), so that is a reversal too | D1, D3; C2, C5, C7, C10c, C13, C13a, C16 |
| 2 | A sibling stage, exclusive with research mode and candidate selection | Extend ADR-0013's stage: less code, but it disturbs a mode under measurement | D1; C20 |
| 3 | A strict JSON action in the reply, not native tool calling | Native `tools`: closer to how models are trained, but tied to engine parser flags the platform owns, and a request argument the reasoning client does not send today | D1, D8 |
| 4 | The agent is a bearer caller of the gateways, checked beside their caller mode, and carries the audit tag | Forward the user's token: true per-user identity, blocked on the identity team and on reversing ADR-0007 V2 | D4; C10, C22, C22a, C23 |
| 5 | Cross-source calls are allowed in one request | One source per request: keeps ADR-0011 D4's containment and gives up the join that motivates the mode | D5; C14 |
| 6 | An observation-only answer stays `unverified_draft` with a fixed label | A fifth verification state: clearer to the user, and a change to a wire and metric contract that needs its own approval | D7 |
| 7 | A separate operation deadline with keepalive and progress frames. Its value is not decided here: it needs its own approval after the paced check. Until the keepalive and that check exist the deadline stays under 300 s, so the Splunk tool waits for them under this decision too | Keep 270 s for good: then only a short z/OS-only loop fits and the Splunk tool can never be offered | D6; C24 |
| 8 | Site qualification before each tool switch, an opt-in pilot after a receipt, a default only by a later concern | No site use until the paired production-profile run exists | D8, D9 |

## Consequences

- An opted-in answer costs up to 6 planning calls, 4 source calls and 2
  follow-up searches, and takes longer; it holds an admission slot for that time. An ordinary
  request is byte-identical to today.
- **Residual risk, stated plainly:** text in a member, an event or a file
  can steer which allowed read happens next and can place a short, validated
  token from one source into a query against another. It cannot reach
  anything the user could not read, write anything, or leave the site. The
  ledger makes every such call visible after the fact; nothing prevents it
  before.
- The protection ADR-0003 took from "the model never chooses" is replaced
  by allowlists, grammars, equal-entitlement premises and visibility. The
  premises are site facts the repository cannot check.
- Docs chats will hold Splunk and GitLab output for 30 days; the feedback
  store and the improvement loop see none of these turns, so tool answers
  are improved from the scenario set and content-free telemetry only.
- The agent pod gains two outbound paths (the gateways) and two Secrets;
  the Splunk token user's quota is shared between Team-model chats and the
  mode.
- New site inputs per tool: the approved roles, the mode's tool allowlist,
  the agent's gateway bearer Secret, the qualification receipt, the owner's
  confirmation for chat storage, and the operation deadline once approved.
- The builds update their owners in the same change:
  [agent.md](../agent.md) (request field, error code, stage contract, policy
  row, stream grammar, settings), `docs/metric-contract.md`, the Pipe
  contract, `docs/team-tools.md`, `docs/deploy.md`, `docs/architecture.md`
  and the amended records above.
- Verification: the prose row of
  [live-stack](../live-stack.md#verification-minimums) for this record; each
  build takes the union of its affected rows.
