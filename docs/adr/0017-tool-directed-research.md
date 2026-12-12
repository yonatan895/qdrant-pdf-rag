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
  **Amended 2026-12-03 (accepted):** "Amendment: role-tiered
  capabilities" at the end of this record lets different sign-in groups
  reach different tools. The maintainer accepted its five points the same
  day; it enables nothing, and with no tier configured D4's all-roles rule
  stands as written.
  **Amended 2026-12-08 (maintainer):** D2's start-up inequality no longer
  counts a tool timeout; once no catalogue tool can still be called the
  loop ends without a planning call and the ledger states the limit
  reached; D6's response starts before the first retrieval on every
  streaming chat turn, a failure after the headers is the stream's error
  frame, and progress frames are written at the moment a step starts or
  ends, never after the fact. Each is marked "Decided 2026-12-08" where it
  stands.
  **Amended 2026-12-09 (maintainer):** "Yes, build the wider ceilings with defaults unchanged". D2's constants become 12
  planning calls, 6 site-source calls per request, z/OS at most 6 and 4
  model-written manuals searches; no default changes, and a default change is a separate decision on
  measurements. Marked "Amended 2026-12-09" in D2 and C6; ADR-0003's header
  points here.
  **Amended 2026-12-10 (maintainer):** "1. I approve both", answering "Approve the 900-second time-budget ceilings, and the ADR-0003 amendment for six z/OS reads in tool research?": the stage
  budget's ceiling becomes 900 s, and z/OS at most 6 in this stage (ADR-0003
  decision 7 for this stage only) is approved. Marked "Decided 2026-12-10" in
  D2.
  **Pointer added (ADR-0020, proposed):** the stage limits under "Why this
  is not an orchestration framework" are stated to bind the stage only. No
  decision of this record changes.
  **Proposed amendment (pending the maintainer):** "Amendment: site search
  templates offered to the agent" at the end of this record (S13).
  **Amended 2026-12-08 (maintainer):** D4's entry is the mode's own
  Pipe-held secret, not the z/OS read's, and that secret admits a read made
  in the mode; it is marked "Decided 2026-12-08" in D4. The build's
  sentences around it, in D4, D10, G2 and C17 and in ADR-0012, are marked
  pending the maintainer's approval where they stand.
  Status note 2026-12-10: D10 step 5, the Splunk tool, is built default-off
  (`splunk_search`: four fixed SMF templates through the Splunk gateway, D2's
  Splunk ceiling of 2, the agent as the gateway's second caller, D4's
  guards (b) and (c) refused at render and deploy), with the
  ADR-0001 and ADR-0015 amendments (C4, C22a, C23) and the
  `docs/architecture.md` update. D6's precondition, the paced check and an
  approved operation deadline before a Splunk tool is offered, is enforced in
  code: the agent's start-up, the chart and validate/deploy refuse
  `splunk_search` unless `TOOL_RESEARCH_SPLUNK_PACED_CHECK` is true (D8 names
  a receipt recorded with the qualification run but no form code can read, so
  the operator's key records it) and the operation deadline exceeds 300 s.
  Under D6's interim rule a tool-research turn's operation deadline stays
  below 300 s whatever `ROUTE_TIMEOUT_S` is until the paced check is
  recorded; the recorded check lifts it (D6, decided 2026-12-10), and the
  operation deadline is then held below `ROUTE_TIMEOUT_S` by validate,
  deploy and the chart and below 3600 s by the agent, with
  `TOOL_RESEARCH_DEADLINE_S` taking 1 to 3599. A site lists the tool
  through the operator path with the record, a route of 302 s or more and
  the mode's own deadline between 300 s and the route
  ([agent](../agent.md#tool-research-paced-lift)). No decision of this record changes.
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
     *The build's reading, pending the maintainer's approval (2026-12-08):*
     only while `dataset_read` is listed (D4 (2)); with `manuals_search`
     alone no step 0 is made.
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
     search plan produced them (ADR-0013's rule), the tools still offered
     (the request's catalogue less every tool that can no longer be called,
     D2), the ledger so far, and fixed-length heads of the excerpts and
     observations held by this request. It reads no chat history and no image, so an observation
     from an earlier turn reaches it only if the user's own turn repeats it.
   - *No first-round evidence, or a trap:* an empty first retrieval, hits
     with no usable excerpt, or a searched text that screens as a trap makes
     zero planning calls and zero tool calls beyond what the existing paths
     do. The empty-hits short-circuit is not amended, so a question the
     manuals cannot seed gets no investigation in the first release. A
     request whose catalogue tools are all at a ceiling before the loop starts
     also makes zero planning calls and zero loop calls (D2).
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
   - *Steps:* at most 12 planning calls per request (6 until 2026-12-09); a
     call that returns `done` is one of them. Step 0 is not a planning call.
   - *Site-source calls:* at most 6 per request (4 until 2026-12-09), step 0
     included, and per source: z/OS at most 6 (2 until 2026-12-09, ADR-0003
     decision 7's number, which the ordinary read path keeps), Splunk at most
     2, GitLab at most 2. A refused or failed call counts.
   - *Manuals searches:* counted apart from source calls: at most 5 with the
     first retrieval included, so 4 model-written ones (3 and 2 until
     2026-12-09, ADR-0013 D4's numbers then).
     **Decided 2026-12-07 (maintainer):** a model-written search matches
     research mode here: its new hits are appended up to ADR-0013 D4's
     packed-excerpt cap, and a search that adds no new hit ends the loop.
     *The build's reading, pending the maintainer's approval:* the cap is
     ADR-0013's own Setting and counts retrieved hits only, the first
     round's and the searches' together, because this stage runs after
     neighbour expansion and ADR-0013's before it; one function computes the
     room for both stages.
     *As built on this train (the mechanism under the rulings of
     2026-12-08 in "Stop rule" below; the build's behaviour, not a ruling
     of its own):* a tool that can no longer be called is not offered in
     the next planning prompt: the manuals search once the search ceiling
     or the cap is reached, a source's tools once its call ceiling or the
     source-call total is reached. Its earlier calls stay among the calls
     the prompt states, and no other byte of the prompt changes. A model
     that asks for a tool that is no longer offered is refused by the agent
     before any call and the loop ends, as every action the agent refuses
     ends it, with the label of that tool's ceiling (`source_call_limit`;
     for the search `search_limit` before `packed_cap`), not
     `unknown_tool`; a request that also fails an earlier check (arguments,
     a repeated read, a query screen) carries that check's label. No call
     is made past a ceiling, and a tool's own ceiling holds back no call of
     another tool. The cap's and the no-new-hit stops carry ADR-0013's
     labels. While one source is the only one built, its ceiling (6) equals
     the source-call total, so the total is reached only with that ceiling.
     With the Splunk tool built (the build's arithmetic, no new ruling):
     z/OS reads at most 6 and Splunk searches at most 2, together at most 6
     source calls per request, step 0 included, so the Splunk tool widens no
     approved total; two searches leave room for four reads.
   - The step and total-source-call ceilings are this record's proposal,
     sized for one chain of three reads, a search and `done`; the z/OS and
     search ceilings are existing ones.
   **Amended 2026-12-09 (maintainer):** "Yes, build the wider ceilings with defaults unchanged", answering "shall I build
   item 1 [raise the ceilings now, defaults unchanged; the research and tool
   ceilings are fixed by ADR-0013 and ADR-0017, so raising them amends both],
   with the two ADR amendments, for the next train?". The constants become the
   numbers above; the Settings keep their defaults (6 steps, 2 z/OS calls, 2
   searches, a 20 s stage budget, an 8,192-token reply cap) and can now be set
   up to the constants (reply cap up to 32,768), so a site tries a longer
   chain with a key, not a release. **Decided 2026-12-10 (maintainer):** the
   stage budget's ceiling becomes 900 s (was 120), so that the raised steps
   are not cut off by the clock. Worst case per request
   at the ceilings: 10 planning calls reachable of the 12 the constant allows
   (each planning call that continues spends a read or a search, and none
   follows the last; 9 when step 0 reads), each with one prompt count; 6 bridge
   reads under the bridge's one identity, step 0 included (was 2); 5
   retrieval calls, the first included (was 3), each with per path one embed
   and the dense and sparse Qdrant legs, at most two paths; the one answer
   call; and the calls any chat turn may make before the stage, one condense
   call on a follow-up with condensation on and one image read on a turn with a
   pasted image. No Splunk
   or GitLab call is made: neither tool is built and each keeps its ceiling of
   2, so the shared Splunk quota (G8) is untouched. The stage budget and the
   answer reserve still bind first: at the default 20 s budget 10 steps fit
   only if a step takes under 2 s.
   *With the Splunk tool listed (built default-off after this amendment; the
   build's arithmetic, no new ruling):* the worst case above changes only in
   its source calls: up to 2 Splunk gateway calls (one `tools/call` each,
   under the agent's caller identity, counted by the gateway-wide caps beside
   Open WebUI's calls, ADR-0015 D10) and then 4 bridge reads instead of 6; the
   10 reachable planning calls, the 5 retrieval calls, the answer call and the
   calls before the stage are unchanged. Each search waits at most
   `tool_research_splunk_timeout_s` (60 s by default, 120 s at most), so two
   wait up to 120 s at the default and 240 s at the ceiling, each cut at its
   own timeout or at the answer reserve, whichever comes first (the stage
   budget is checked only before a search starts); a cut search's
   Splunk job runs on. Under D6 the tool needs an operation deadline above
   300 s: at 301 s with the default 232 s reserve the stage has at most 68 s
   from handler entry, the first retrieval and step 0 included, so one search
   at the default timeout can finish only if the steps before it take under
   8 s, and a second, if the stage budget lets it start, is cut. Both
   searches reach their 120 s timeouts only with a stage budget above 120 s
   plus the two planning calls that start them (the second must start before
   the budget ends) and an operation deadline above 473 s (the 232 s reserve,
   its 1 s guard and 240 s), plus the time of the planning calls and reads
   between them.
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
     the request and the shared quota, so a finished result is kept.
     **Decided 2026-12-08 (maintainer)** (it replaces
     the sum that also counted the largest enabled tool timeout): Start-up
     refuses the mode unless
     `stage budget + the answer reserve < operation deadline` (D6). No tool
     timeout is in the sum: no planning call, read or search is awaited past
     the start of the answer's reserved time, so a slow call shortens the
     investigation and is stated in the ledger, and it cannot take the
     answer's time.
     **Decided 2026-12-07 (maintainer):** a search has a third outcome. One
     still running when the answer's reserved time starts is no longer
     awaited: the turn is answered from the evidence held, the ledger states
     that the search did not finish, and the request is not a `502`.
   - *Stop rule:* the loop ends on `done`, on any bound, on a malformed
     reply, on an action that fails validation (D3), on a repeated action
     (same tool and arguments), or on a failed planning call. It then makes
     the one answer call with everything held. Nothing is repaired or
     retried, and no partial answer is invented.
     **Decided 2026-12-08 (maintainer):** a bound is also reached when no
     catalogue tool is left to offer. The loop then ends without a planning
     call, so the model is not asked whether it is done. The stop reason is
     that of the ceiling the loop's last call reached, or of the first tool
     in the catalogue's order (the operator's `TOOL_RESEARCH_TOOLS`) when
     the loop made no call (step 0 at a lowered z/OS ceiling, a first round
     that fills the cap). The step limit and the stage budget are checked
     before that (the build's order), so a last permitted call that also
     used the last step or outlasted the stage budget is stated as that
     limit. With one tool in the catalogue, the loop therefore ends after
     that tool's last permitted call.
   - *When a bound ends the loop,* the ledger's last line is a fixed
     sentence naming the stop reason from a closed vocabulary, so the user
     sees that the investigation was cut short, not concluded.
     **Decided 2026-12-08 (maintainer):** a ceiling that leaves no tool to
     offer writes its sentence too, also when no planning call was made and
     also when the model would have answered `done`: the sentence states
     which limit was reached, not that the model wanted another step. The
     three stops before the loop (a trap, no hits, no usable excerpt)
     still write no sentence.
   - *Failures:* a tool call that is refused, not found or unavailable is an
     observation outcome (ADR-0003 decision 6), stated in the ledger, and
     the loop may continue. A failed manuals search stays the fixed
     retrieval failure (code `upstream_error`, message "retrieval failed";
     ADR-0013 D6) and an expired deadline the fixed `deadline_exceeded`.
     Each ends the turn. The stage runs inside the response stream (D6), so
     each is carried as the stream's error frame with that code and message,
     followed by the end of the stream; the turn is recorded as failed with
     the same outcome label, span status and log lines as the HTTP error it
     replaces. (Decided 2026-12-08, maintainer.)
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
     **Decided 2026-12-08 (maintainer)** (it replaces the entry rule above,
     kept here as accepted): *Entry.* The mode runs only for a request that
     carries the mode's own Pipe-held secret and exactly one well-formed
     audit tag, in the header pair and by the mechanism of ADR-0012 D3(d)
     and D3(e). The secret is the mode's, not the z/OS read's, so the mode
     runs with z/OS reads off. A request that asks for the mode without them
     gets the same fixed `422` as a deployment with the mode off, so a
     caller that bypasses the Pipe learns nothing. The secret admits the
     request and opens no source: a tool that reads a live source is listed
     only while that source's own switch and deployment guards hold (for
     `dataset_read`, ADR-0012 D3(a) to D3(d)), and a read made in the mode
     is admitted by the mode's secret.
     *The build's three sentences, each pending the maintainer's approval
     (2026-12-08):* (1) A request that carries the field, `true` or
     `false`, is compared with the mode's secret and no other: the z/OS
     read's secret on it is a wrong secret, and the same `422`. An explicit
     `false` that is admitted is an ordinary turn that plans no z/OS read.
     (2) Step 0 is made only while `dataset_read` is listed, as T2 says of a
     tier. (3) So revoking the z/OS read's Pipe secret does not stop a read
     made in the mode; switching z/OS reads off, or taking `dataset_read`
     off the tool list, does.
   - *Every tool call carries the tag.* The bridge call logs it as today.
     *The build's sentence, pending the maintainer's approval
     (2026-12-08):* The tag has one key per deployment: the key of ADR-0012
     D3(d) while z/OS reads are on, so a user has the same tag on the ordinary
     read and in the mode, and a key of the mode's own, in its own Secret,
     while they are off; no tool call is made without one.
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
     *(Amended, accepted 2026-12-03: under "Amendment: role-tiered
     capabilities" the Pipe holds one secret per tier and the agent one
     caller credential per tier and source, T2 and T5.)*
   - *Who can reach it.* On the Docs path the agent sees no group, so the
     Team-model grant of ADR-0014 D4(b) protects nothing here. Each tool
     switch is refused at render and deploy unless every sign-in and admin
     role is an approved role for that source (ADR-0012 D3(b)) and the
     caller paths of ADR-0012 D3(c) are closed. Each premise is restated for
     this audience: E1, E3 and E4 hold only while everyone who can reach the
     mode can already read everything that tool can return.
     *The build's sentence, pending the maintainer's approval
     (2026-12-08):* The manuals search has no source of its own to guard: it
     returns what `/v1/search` returns to every signed-in user (E2), so its switch
     needs the mode's secret and the tag key and no guard of another source.
     *(Amended, accepted 2026-12-03: when a tier is configured,
     "Amendment: role-tiered capabilities" replaces this all-roles rule with
     one premise per tier, T4. With no tier this bullet stands as written.)*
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
   - *Keepalive.* The response starts as soon as the request has been
     validated and admitted, before the first retrieval, step 0 and the
     loop. From then until the first answer token the agent writes an SSE
     comment line whenever a fixed interval has passed without a frame. This
     is the rule for every streaming chat turn, in the mode or not. Refusals
     the agent decides alone (validation, the mode's own refusals,
     admission, the serving gate and, on a turn without images, the
     embed-input bound of every search text known without a model call)
     remain ordinary HTTP errors.
     (Decided 2026-12-08, maintainer.) By code reading the docs Pipe skips
     every line that is not `data:`. The hop limits are measured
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
     requires. **Decided 2026-12-08 (maintainer)**
     (it replaces the sentence that counted a 60 s Splunk timeout in D2's
     sum): Under D2's inequality that leaves, beside an answer reserve near
     the recorded 232 s, less than 68 s before the answer's reserved time
     starts. A Splunk search with its 60 s timeout can be cut there (D2),
     and cutting the wait does not stop the Splunk job, so
     **no Splunk tool is offered before that check**, and only a short loop
     fits. The site HAProxy's behaviour is a site-qualification item (D8).
     **Decided 2026-12-10 (maintainer):** the operator's record of the paced
     check (`TOOL_RESEARCH_SPLUNK_PACED_CHECK=true`) lifts the interim bound,
     and the operation deadline's bound is then the route timeout's.
   - *Progress.* Each stated step (the first retrieval, step 0's read, a
     planning call, the read or search it asked for, the answer call; each
     has its own number, so a planning call and the call it asked for, one
     step in D2, are two here) emits a frame when it starts and, unless it
     ends the turn, a frame when it ends, at that moment, each with empty
     `choices` and one `progress` object: its number (the same on both
     frames), a closed kind (planning, a source read, a manuals search,
     answering) and a closed state. The answer call emits its start only:
     the terminal frame is its end. A step that fails the turn has no end
     frame; the error frame follows its start. A planning call that is not
     made, because no tool was left to offer, has no frame. No frame is
     written after the fact for a step that has already ended. (Decided
     2026-12-08, maintainer: a frame as a step starts and as it ends, at
     that moment and none after the fact. Which steps have no end frame,
     and that a planning call not made has none, is the build's
     behaviour.) By code reading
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
   - The operator console (retired by [ADR-0018](0018-retire-operator-console.md)) and `/v1/answer` get no mode field.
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
     **Decided 2026-12-07 (maintainer):** the ledger line of a manuals
     search states how many of the excerpts it added are in the answer
     prompt, counted from the final packed prompt and not from the hits
     appended. *As built (2026-12-08):* the line reads `Follow-up search of
     the manuals, outcome: complete (excerpts found: N, added: M, in the
     answer: K).`: N is every excerpt the search returned, those already
     held included; M is the number appended once the cap is applied, the
     number the planning prompt states and the span counts; K of those M
     are in the answer prompt. The ledger is part of the answer text, so a
     client that resends the conversation sends it back as history: a later
     turn's answer prompt holds the earlier ledger, its stop sentence
     included, and its planning prompt and searches do not. With follow-up
     condensation on (off by default) the condensation call also reads the
     earlier answer, its ledger included, and writes the query that is then
     searched and shown to the planning call.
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
     *As built (2026-12-10):* the docs Pipe's final status counts every
     entry of the response's `observations` whose outcome is `complete` or
     `truncated`, per source label, and adds one part, for example
     `Includes a z/OS observation and a Splunk observation — live text, not
     manual citations`; a single `zos_observation` with such an outcome
     counts as one z/OS read when the list holds none, and a source the Pipe
     has no label for counts under `live`. One z/OS read keeps its earlier
     text; the other strings are proposed text, pending the maintainer. The
     fixed part for an answer that rests on observations only is not built.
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
     labelled as such. *(Amended, accepted 2026-12-10: no stand-in lane
     exists, so this replaces the stand-in calibration. The thresholds are
     proposed from the scripted rung (D9 rung 1) and brought to the
     maintainer; the first run on a development namespace with the site's
     model is recorded as the calibration and labelled so. The thresholds
     stay proposed until the maintainer approves them.)*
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
     the thresholds *(amended 2026-12-10, D8: the first development-namespace
     run with the site's model, labelled as the calibration)*. (3) The site qualification receipt gates each tool's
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
    switch, or without its render guards (D4), is refused. *(Amended,
    accepted 2026-12-03: with tiers configured, a tool switch is refused unless every
    tier that lists the tool passes the tier guards of "Amendment:
    role-tiered capabilities", T3; with no tier configured the rule above is
    unchanged.)* *The build's wording, pending the maintainer's approval
    (2026-12-08):* a tool switch without the mode switch, without the mode's
    own Secret, or without its render guards (D4), is refused. The docs Pipe
    lists one extra entry only when the mode is on, by the chart-value
    mechanism of ADR-0013 D5, and the entry answers at the standard effort.
    Order of changes, each default-off and each updating its owner
    documents:
    1. Keepalive, progress frames and the operation-deadline mechanism,
       with the paced check (no mode yet; ordinary buffered requests
       byte-identical).
    2. The stage with `dataset_read` and manuals search against the mock
       bridge: bounds, ledger, generalised frame, audit, feedback
       suppression, hermetic rung 1.
    3. The scenario set, the qualification command and the stand-in
       calibration record. *As built (2026-12-10):* the set and the command
       ([tool-research qualification](../eval.md#tool-research-qualification)),
       for the two tools on main, with thresholds proposed and pending the
       maintainer; the calibration record (D8 as amended 2026-12-10), the
       cross-source join and trap classes, the paired deterministic-only
       report and the paced check are not part of it.
    4. The Pipe entry, chart switches and render guards, with the Open
       WebUI lane.
    5. The Splunk tool, only after step 1's paced check and an approved
       operation deadline: the agent as a gateway caller, the ADR-0015 and
       ADR-0001 amendments and the `docs/architecture.md` update ADR-0001
       requires, the shared-quota check.
    6. The GitLab tool, with the ADR-0014 amendment. *As built
       (2026-12-10, default off):* two tools, `read_file` and
       `read_job_log`, with exact arguments checked against the
       gateway's listed schema and the agent's own grammar before any
       call, no search or listing tool, D2's ceiling of 2 (a refused or
       failed call counts), the GitLab frame declared once in
       `prompt_frames`, answer records suppressed for chats holding them
       (C9), the agent as the gateway's second caller (C22, C22a), and
       scenarios in the qualification command; a tool with no scenarios
       there cannot be listed. The ADR-0014 amendment is written there,
       approved by the maintainer on 2026-12-10
       ([agent](../agent.md#tool-directed-research)).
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
  responses, logs and spans are byte-identical to today, except what D6
  gives every streaming chat turn (decided 2026-12-08: the response starts
  before the first retrieval, with keepalive comments, and a failure after
  the headers is an error frame).

These limits bind the tool-research stage of one answer. A batch pod that the
chart renders on a schedule or on an operator's command (the ingest Job, the
scheduled site evaluation) is not part of the stage (as built, awaiting the
maintainer's decision; [ADR-0020](0020-scheduled-site-evaluation.md), proposed).

## Guarantees and what establishes them

| Guarantee | State that establishes it | Who can change that state | Valid for | What forbids the counterexample |
|---|---|---|---|---|
| G1. A tool call is a catalogue read with validated arguments | The source constant, the start-up catalogue (registered tools ∩ operator allowlist), D3's validators, then the bridge or gateway's own checks | Code, through a release; the operator, by restart | Until restart | **Required of the build:** bypass tests per tool (unknown tool, extra key, grammar tricks, a tool listed by a server but not by the operator); the sources' existing bypass suites still pass |
| G2. No call without a signed-in user's tag | The Pipe secret and tag check, decided once per request (D4). *The build's wording, pending the maintainer's approval (2026-12-08):* the mode's own Pipe secret and tag check, decided once per request (D4) | Holders of the Secret (ADR-0012 D3(e)); the operator. *The build's wording, pending the maintainer's approval (2026-12-08):* holders of the mode's Secret (the same pods and readers as ADR-0012 D3(e)'s); the operator | Until rotation | **Required:** a mode request without the secret is identical to mode-off; no audit line lacks a tag. As in ADR-0012, any holder of the Secret can forge a tag: the tag attributes, it does not authenticate |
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
| C6 | ADR-0003 decision 7 | "At most 2 source calls per request" and "no retry beyond connect-phase, no polling or background acquisition" | Confirmed for z/OS (D2). **Extended**: the per-request total across sources is 4. **Amended 2026-12-09 (maintainer)**: in this stage the total is 6 and z/OS at most 6; the ordinary read path keeps 2 |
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
| C14 | ADR-0011 D4 | "A single model with every tool attached. [...] The reason is containment: tool output is untrusted, and text injected through one tool's output can only steer the tools attached to that model." | **Amended**: Team models keep the separation, as a default (ADR-0011 D4 as amended 2026-12-08); the mode attaches several read tools to one request and replaces that containment with D5 (point 5, decided 2026-12-03) |
| C15 | ADR-0011, shared credentials | E1, E3, E4 premises; "Agent class" cells | Premises **restated** for the mode's audience (D4); two service-to-service caller credentials added (the agent at each gateway). Agent-class cells unchanged: none |
| C16 | ADR-0012 D1 | "The model never chooses a read, and manual, retrieved or model text never names one: the target comes from the user's question and must pass D2." | **Amended** on a mode request: a model-named target must still pass D2. Unchanged for step 0 and every ordinary request |
| C16a | ADR-0012 D3(d) | The audit line: "request ID, tool/target name, outcome and byte count" with the keyed tag | **Generalised**: one such line per tool call, with step and source (D4) |
| C16b | ADR-0012 G4 (D6, Option 7A) | Answer records are suppressed "when the turn called `fetch_live` or any prior message in `messages` carries the fixed z/OS observation citation marker" | **Generalised** to any site-source call and any observation marker (D4) |
| C17 | ADR-0012 D3(e) | "the secret gates dataset reads and nothing else" | **Amended**: it gates every source read the agent makes (D4). *The build's wording, pending the maintainer's approval (2026-12-08):* narrowed to the ordinary read: a request that asks for the mode is admitted by the mode's own secret in the same header pair, and that secret admits a dataset read made in the mode while z/OS reads are on and `dataset_read` is listed (D4) |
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
belongs to. None of the eight remains open.
Later rulings of the maintainer (2026-12-07 and 2026-12-08) are folded into
D2, D4, D6 and D7 and marked there with their date; the wording is proposed text
until he approves it, except D4's entry rule, which is his text. Two parts of
the build stay pending his approval: the reading that D2's packed cap counts
retrieved hits only, and the sentences around D4's entry rule (in D4, D10, G2
and C17, and in ADR-0012), each marked where it stands.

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

- An opted-in answer costs up to 12 planning calls (10 reachable), 6 source
  calls (at most 2 of them Splunk searches) and 4 follow-up searches (D2 as
  amended 2026-12-09), and takes longer; it holds an admission slot for that time. An ordinary
  request is byte-identical to today, except for D6's rule for every
  streaming chat turn.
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

## Amendment: role-tiered capabilities

- **Status:** accepted by the maintainer on 2026-12-03 (in session, relayed
  by the coordinating session); record pending merge. It was drafted the
  same day on his direction ("in the future, we would like to serve
  capabilities based on different IdP roles"). He decided all five open
  points as recommended; "Decided points of this amendment" lists them.
  Accepting it enables nothing: no tier exists until an operator configures
  one, and each tool keeps its own switch and receipt (D8, D10). It
  **amends** D4 ("Who can
  reach it", the caller credential) and D10 (the switch rule) of this
  record, [ADR-0010](0010-team-tools-on-open-webui.md) (the trust-model
  sentence on access grants and TD7's "per-user Splunk authentication is
  required", for the Docs path only), [ADR-0011](0011-gateway-caller-classes.md)
  (one named exception per tier credential) and
  [ADR-0012](0012-zos-dataset-read-pilot.md) (D3(b) and D3(e), for a tier's
  z/OS read only). Those records carry a pointer to it.
- **Why.** D4 refuses a tool switch unless every sign-in and admin role is
  approved for that source. That is all or nothing: one sign-in role that may
  not see a Splunk index keeps the Splunk tool off for everyone. The end
  state is each call under the user's own verified token, which D4 already
  names and which is blocked on the identity team (group claims in the
  access token, a token exchange per gateway audience, ADR-0010 TD6). This
  amendment is a bridge to that end state, built from parts that exist:
  Open WebUI already receives the IdP's groups at every sign-in and already
  grants a model to a group ([deploy](../deploy.md#docs-front-end)), and the
  agent already acts on a Pipe-held secret (ADR-0012 D3(e)).

### Terms

- **Tier:** an operator-named capability set: the tools of this mode that a
  request may use, the groups it is meant for, and the credentials it reads
  with. Tiers are independent sets, not levels; a user in two groups sees
  two entries.
- **Tier entry:** the one docs Pipe entry of a tier (for example "Rosetta +
  Splunk"). It asks for the mode, at the standard effort (D10).
- **Tier audience:** the IdP group names whose members are meant to reach
  the tier entry, plus every Open WebUI admin role (T6). "Role" in the
  maintainer's direction is an IdP group here. Sign-in and the admin check
  read the roles claim; model grants follow the groups claim. That both
  claims are issued from the same directory groups is a site fact
  ([deploy](../deploy.md#docs-front-end)), recorded with the premise (T4).
- **Profile:** at a gateway, one source credential with its own allowlists
  and limits. A tier names at most one profile per source.
- **Ordinary entries:** the depth entries and the ADR-0013 entry. They belong
  to no tier and are unchanged.

### Decisions

1. **T1, a tier is a Pipe entry that Open WebUI grants to groups, and the
   repository states plainly that Open WebUI decides who gets it.** Each
   tier has one entry, listed only while the tier is configured. A
   registration step creates the tier's Open WebUI groups under the names
   the IdP sends (group creation from claims stays off) and grants the entry
   to those groups and to nobody else.
   - *This is a real change of trust.* ADR-0010 says "Open WebUI model and
     tool access grants are user experience and defence in depth only",
     because there the gateway verifies the user's token itself. On the Docs
     path nothing behind Open WebUI sees a user or a group. Under D4 as
     accepted that does not matter, because every sign-in may read
     everything. With tiers it does: the grant, a row in Open WebUI's
     database, is the only thing that separates a member of one tier from a
     member of another. The maintainer accepted that for the Docs
     path, as a bridge (point 1, decided 2026-12-03).
   - *What is checked and what is not.* The chart keeps model access control
     on (`BYPASS_MODEL_ACCESS_CONTROL=false`, already fixed). By default
     users cannot create API keys or workspace models; both are default
     permissions that an admin can widen for a group (T6). Three facts are
     **gating build checks** on the pinned image, because the Kind lane has
     observed them for a Team model only, not for a Pipe entry: a tier
     entry with no stored grant is visible to admins only; a user without
     the grant who names the entry id directly is refused before the Pipe
     runs (400 "Model not found"); and a user without the grant on a tier
     entry cannot reach it through any stored model that wraps it, whoever
     owns the wrapper. If the pinned image checks only the wrapper's grant,
     the drift check fails on every wrapper of a tier entry. If the first
     or the second fact does not hold, this amendment cannot be built as
     written.
   *Alternatives considered:* one Open WebUI instance per tier (rejected:
   ADR-0010 TD1's cost, doubled per tier); one entry, with the tier chosen
   from a role string (rejected, see "Rejected alternatives").
2. **T2, the agent learns the tier from the secret, and from nothing else.**
   - Each tier has its own operator-created Secret, in the form of ADR-0012
     D3(e) (same shape rule, never in git, values, flags, logs or traces).
     The Open WebUI pod and the agent pod both reference it. The Pipe keeps
     a fixed map from tier entry to that tier's secret and sends the secret
     of the entry Open WebUI admitted, with the audit tag, in the existing
     header pair. It sends no tier name, role, group or user field, and it
     reads no group: **the Pipe never asserts a role.** It only repeats
     which entry Open WebUI let the user call.
   - The agent holds a closed table of at most 4 tiers (a constant ceiling).
     It compares the presented secret with every configured tier's secret in
     constant time, with no early exit. Exactly one match with a well-formed
     tag selects that tier. Anything else on a mode request gets the same
     fixed `422` as a deployment with the mode off (D4 "Entry").
   - The request's catalogue is the start-up catalogue (D3) intersected
     with the tier's tool list. A tool outside it is not in the planning
     prompt and fails validation if the model names it. Step 0 runs only in
     a tier that lists the z/OS read.
   - *What separate secrets buy, and what they do not.* They do not isolate
     tiers from each other inside Open WebUI: all of them sit in one pod and
     one Function, and an admin can read them (T6). They buy three things:
     no role string crosses the hop, so the agent has no code path that
     parses an identity claim it cannot verify; one tier can be switched
     off or rotated without touching another; and the slot the secret fills
     is the slot a verified token fills later (T9).
   - Secrets must differ: render refuses two tiers that name the same Secret
     and key, deploy preflight refuses equal values (compared by digest,
     never printed), and neither may equal the ADR-0012 Pipe secret, the
     audit key, a bridge bearer or a gateway credential.
3. **T3, configuration: one block per tier, refused unless complete.** Key
   names are the build's; the content is fixed here. Per tier: a name
   (lower-case letters, digits and hyphens, at most 24), the entry's display
   text (operator configuration, never source output), the audience's group
   names, the approved-admin list (the admin roles the site has confirmed
   for this tier, T6), the tool list, the tier's Pipe Secret, and per source
   it uses the agent's caller credential for that tier (T5). Render and deploy refuse:
   - a tier with no group, no tool, or a tool whose own switch is off or
     whose source has no caller credential and profile for this tier;
   - a tier while the mode switch is off, or more than 4 tiers;
   - a tier that does not list every `OPENWEBUI_OIDC_ADMIN_ROLES` value in
     its approved-admin list (T6);
   - any tier while a caller path of ADR-0012 D3(c) is open (`AGENT_ROUTE`,
     the agent NetworkPolicy off, extra `allowedNamespaces`, the
     monitoring-namespace rule);
   - chat sharing or sharing with all users switched on in chart values
     while any tier is configured (T7; folder sharing and the
     workspace-models permission are already fixed off in the chart);
   - a duplicated or reused secret (T2).
   After deploy, the registration step writes each entry's grant from the
   tier block and a drift check reads back, and fails on any difference in,
   every tier entry's stored grants; any stored model whose base model is a
   tier entry; the default and per-group permissions for chat sharing, API
   keys and workspace models; and the installed Functions (ids and content
   digests against the chart's). The site runbook runs it after every
   deploy and on a schedule. **No tier configured is today's behaviour:** D4 and
   D10 apply as accepted, with one mode entry and the all-roles guard, so
   nothing changes for a site that sets no tier. With tiers configured, the
   untiered mode entry is not listed.
4. **T4, the entitlement premise is per tier, and it replaces the all-roles
   rule.** For each tier and each source it uses, the site records, and the
   operator confirms by naming the tier's groups: *every member of the
   tier's audience can already read, with their own account, everything
   that tier's profile of that source can return.* ADR-0011 D1's rule
   ("every user who can reach that credential's data through the product has
   the same entitlement") is applied per tier credential instead of per
   deployment: the users who can reach a tier's credential are the tier's
   audience. The premise is reviewed, and recorded at the site, when a tier
   group's membership rule, a profile's scope, an allowlist or the admin
   group changes. The repository cannot check it; it can only refuse a
   configuration that does not state it.
   - This is the "new decision" ADR-0010 TD7 requires when entitlements
     differ. TD7 names per-user Splunk authentication as the answer. This
     amendment chooses per-group credentials first, because per-user
     authentication is blocked, and keeps TD7's answer as the end state
     (T9). Team models are unchanged: one group, one token, TD7 as written.
5. **T5, credentials: one caller credential per tier and source, mapped by
   the gateway to one profile.** Instead of D4's single
   `service:rag-agent` caller, the agent presents the tier's own bearer
   and is the caller `service:rag-agent/<tier>`. The gateway maps that
   caller to exactly one profile and reads with that profile's source
   credential (for Splunk, a token whose role sees exactly the tier's
   indexes; for GitLab, a read-only token and project allowlist for the
   tier). A caller with no profile is refused; a profile is never chosen by
   a request field. Each profile is its own named exception under ADR-0011
   with T4's premise, and has its own in-flight and per-minute limits, so
   one tier cannot spend another tier's quota (G8 holds per profile).
   *Alternative considered:* one gateway Deployment per tier, which needs no
   gateway change. Rejected as the design, allowed as a site layout: the
   profile table is what T9 reuses, and a Deployment per tier would make the
   agent, not the gateway, choose the credential.
6. **T6, what Open WebUI admins can do, stated as trust.** An Open WebUI
   admin can grant any entry to any group or user, change a group's members
   and permissions, see every entry without a grant, read chats through the
   database or a Function (ADR-0007 S3), and install a Function that reads every tier secret from
   the pod. An admin can also widen a group's default permissions (API
   keys, workspace models, sharing). No repository control prevents any of
   these. What an admin cannot do from Open WebUI: add a tier or a tool,
   turn a switch on, widen a profile's source credential, index list,
   project list or dataset allowlist, raise a limit or a bound of D2, or
   make the agent call anything outside the tier's catalogue. Those are
   operator and source-owner state, behind the render and deploy refusals.
   So the most an admin can do is let more people, or themselves, read what
   an existing profile already returns. Therefore:
   - every admin is in every tier's audience, and T4's premise must hold for
     them: an admin role is approved for every tier or tiers are refused
     (T3). A site that cannot say this of its admins cannot use tiers;
   - admins are trusted not to widen a grant, a permission or a wrapper. The
     drift check (T3) finds those after the fact, and cannot see a secret
     that was read; it does not prevent the reads made in
     between, and those are attributable only through the audit tag (T8);
   - the admin role stays limited to the named owners through an IdP group
     (ADR-0007 S3), now for this reason as well.
   The same trust already exists in ADR-0012 D3(e) ("Open WebUI admins
   (functions run code in that pod), all inside E3's premise"); tiers make
   it carry more, because admins now stand between groups with different
   entitlements.
7. **T7, stored chats do not cross tiers.** A tier chat holds that tier's
   observations for the retention window. Under the all-roles rule a share
   link could show such a chat only to someone equally entitled. With tiers
   it could show it to someone outside the tier, so chat sharing in chart
   values is refused while any tier is configured (T3). Folder sharing is
   already fixed off (ADR-0007 S2). An admin
   can still switch sharing on for a group in the admin UI; that is inside
   T6's trust and the pilot's no-share runbook rule (ADR-0012 D3(c)).
   Feedback suppression (D4) is unchanged, so no tier turn reaches the
   feedback store. A user who continues a tier chat on an ordinary entry
   sends their own earlier observations to the agent as history, which is
   the same user reading their own chat.
8. **T8, audit.** Each audit line of D4 gains the tier name, a closed
   operator-configured label. The gateway's decision log records the caller
   `service:rag-agent/<tier>` and the profile, and the SPL attribution
   comment stays the tag-derived hash (C22a). The tag still attributes and
   authorizes nothing. Spans and metrics may carry the tier name as a
   label, bounded by the 4-tier ceiling. No line records a group or a role,
   since the agent never sees one.
9. **T9, migration to the user's own token is a change of resolver, not of
   shape.** Three things are built now so that they stay: the request
   catalogue as an intersection (T2), the gateway's caller-to-profile map
   (T5), and the tier label in the audit line (T8). When the identity team
   delivers group claims in the access token and a single-audience exchange
   per gateway (ADR-0010 TD6), a separate decision record:
   - lets the Pipe forward the user's token, reversing ADR-0007 V2's "the
     Pipe never declares `__oauth_token__`";
   - has each gateway verify it with the existing caller-verification
     library (`src/mainframe_rag/mcp/tool_auth.py`) and resolve the profile
     from the verified group instead of from the tier bearer, or read with
     the user's own source token where one exists (GitLab, ADR-0010 TD4);
   - has the agent take the request's tool set from what the gateways
     accept for that token, so tier entries can collapse into one;
   - keeps one Pipe secret as ADR-0012 D3(e)'s "came through the Pipe"
     gate, and retires the per-tier secrets and bearers.
   From then on Open WebUI's grant is user experience again, as ADR-0010
   says. z/OS does not move with it: the bridge still reads with one RACF ID
   (T10), so its premise remains, keyed by a verified group instead of a
   tier secret.
10. **T10, z/OS is in a tier or not; it has one scope.** The bridge logs on
    with one RACF ID bound to one `EgressIP` terminal alias and one
    allowlist (ADR-0012 D3, D4). A tier cannot have a narrower or wider
    z/OS view than another: every tier that lists a z/OS tool reads with
    that one ID, and T4's premise for it is ADR-0012 E3's, restated for the
    union of those tiers' audiences. A second scope is a second bridge, ID
    and terminal binding, and a new decision record.
    - *The ordinary read is not tiered.* ADR-0012's deterministic read on
      the ordinary entries keeps its own switch, its own Pipe secret and its
      all-roles guard D3(b), unchanged: every sign-in can reach an ordinary
      entry, so its audience is every sign-in role.
    - *What changes in ADR-0012 (point 3, decided 2026-12-03).* Today the bridge exists only
      while that ordinary read is on. This amendment lets the bridge be
      deployed for a tier's z/OS read while the ordinary read is off; then
      D3(b)'s all-roles guard is replaced, for that deployment, by the tier
      guards, and D3(e)'s secret by the tier's. A site whose sign-in is
      wider than the mainframe team can then offer z/OS reads to the team
      alone. Guards D3(a), D3(c) and D3(d) and all of D2 and D4 apply
      unchanged.
11. **T11, revocation windows.** Stated per state, as G2 of ADR-0012 does:
    - *A person leaves a tier's IdP group.* Open WebUI re-syncs groups at
      each sign-in, so the grant is lost at the next sign-in. An open
      session lasts up to 8 hours
      ([revocation window](../deploy.md#docs-front-end)), and for that time
      the person keeps the tier entry. An admin can remove the person from
      the Open WebUI group or end the account's sessions, but neither is
      observed to act sooner. Whether a group removal applies to the next
      request of an open session, whether a sign-in with no groups claim
      keeps the stored groups, and whether ending an account's sessions
      takes effect on the next request are **build checks** on the pinned
      image. Until all three are observed, the established bound is the
      8-hour session, and the only immediate stop is the tier-secret
      rotation below, which stops the tier for everyone.
    - *A tier must stop for everyone.* The operator removes or rotates the
      tier's Pipe Secret and restarts both Deployments; until both run the
      new value the tier gets the fixed `422`. The source owner can also
      revoke the profile's credential at the source, which takes effect at
      once and turns the tier's calls for that source into `unavailable`
      observations.
    - *What is not revoked.* Chats the person already holds keep that
      tier's observations until the retention purge (30 days); an admin can
      delete them. An admin's API keys keep working until the account is
      demoted or deleted.

### Caller classes (ADR-0011)

| Caller | Class | Credential and premise |
|---|---|---|
| A tier-entry user, through the agent | User class, by a named exception per tier and source | The tier's profile credential at the gateway (Splunk, GitLab) or the one RACF ID (z/OS). Premise T4. E1, E3 and E4 keep their text for Team models and the ordinary read; each tier profile is a further exception of the same form |
| `service:rag-agent/<tier>` at a gateway | Service-to-service caller credential, not a user and not the agent class | Checked beside the gateway's caller mode (D4). Never accepted as a user token; a user token is never accepted as it |
| Improvement agents | Agent class | None, unchanged. No tier secret, tier bearer or profile is issued to them, and they test tiers against mock sources only |

### Guarantee and what establishes it

| Guarantee | State that establishes it | Who can change that state | Valid for | What forbids the counterexample |
|---|---|---|---|---|
| G9. A request uses a tier's tools only if Open WebUI admitted its user to that tier's entry, and reads only what that tier's audience may read | The stored grant of the tier entry; group membership as synced at sign-in; the tier secret; the gateway's caller-to-profile map; the site premise T4 | Open WebUI admins (grants, groups, Functions); the IdP (membership); the operator (tier blocks, Secrets); the source owner (profile scope) | A grant: until an admin edits it. Membership: until the next sign-in, at most 8 hours for an open session. A secret: until rotation | **Required of the build:** a user without the grant who names a tier entry id is refused before the Pipe; a request with tier A's secret never gets a tool outside tier A's list and never reaches tier B's profile; the render and preflight refusals of T3; the drift check fails on an added grant. **Not forbidden, and accepted in T6:** an admin widening a grant, a permission or a wrapper between two drift checks; an admin reading a secret, which leaves no state a check can see |

### Clauses relied on, confirmed or amended by this amendment

Quoted from 5af1d20a.

| # | Where | Clause | Effect |
|---|---|---|---|
| A1 | This record, D4 | "Each tool switch is refused at render and deploy unless every sign-in and admin role is an approved role for that source" | **Replaced** when a tier is configured, by T3 and T4. Unchanged with no tier |
| A2 | This record, D4 | "A call that presents it is the caller `service:rag-agent` with its own limits" | **Amended**: one caller per tier, each mapped to one profile with its own limits (T5) |
| A3 | ADR-0010, trust model | "Open WebUI model and tool access grants are user experience and defence in depth only." | **Amended for the Docs path while tiers are the bridge**: the grant is the control between tiers (T1). Unchanged for Team models, where the gateway verifies the user |
| A4 | ADR-0010, considered options | "Open WebUI would become the only control in front of Splunk and GitLab." | The stated risk is **accepted between tiers**, bounded by T4's premise, T6's admin rule and the drift check. Identity headers stay rejected (below) |
| A5 | ADR-0010 TD7 | "per-user Splunk authentication is required, and that needs a new decision before the change" | **This is that decision, for the Docs path**: per-group profiles first, per-user authentication as the end state (T4, T9) |
| A6 | ADR-0011 D1 | "every user who can reach that credential's data through the product has the same entitlement" | **Applied per tier credential** (T4). The rule's text is unchanged |
| A7 | ADR-0012 D3(b) | "render and deploy refuse enabling reads unless every value in `OPENWEBUI_OIDC_ALLOWED_ROLES` and `OPENWEBUI_OIDC_ADMIN_ROLES` is in an approved-roles setting for z/OS reads" | Unchanged for the ordinary read. **Amended** for a bridge deployed only for tiers: the tier guards apply instead (T10) |
| A8 | ADR-0012 D3(e) | "Open WebUI admins (functions run code in that pod), all inside E3's premise" | Relied on and **extended**: admins hold every tier secret, inside every tier's premise (T6) |
| A9 | ADR-0007 V2 | "the Pipe never declares `__oauth_token__`" | Confirmed. The Pipe gains no parameter; it selects one of several held secrets by entry |
| A10 | ADR-0010 TD1 | "Each tool set is offered only through its own "Team" model, visible to the team group." | Confirmed for Team models, as a default (ADR-0010 TD1 as amended 2026-12-08). Tier entries are Docs Pipe entries with no tool attached in Open WebUI |

### Rejected alternatives

- **The user's own token from the Pipe to the gateways, now.** The right end
  state and T9's target. Rejected for now because it is blocked outside the
  repository: the access token carries no group claims and no
  single-audience exchange exists (ADR-0010 TD6, go-live input 1). Building
  it against a multi-audience token would break TD6's hard requirement.
- **A user or role header signed by Open WebUI** (its forwarded user-info
  headers, or a token it signs). ADR-0010 rejected "Trusting Open WebUI's
  identity headers or its own audience", and its trust model says
  "`X-OpenWebUI-*` headers never authorize". Tiers also rest on Open WebUI,
  so the difference is stated exactly: a header makes the agent parse and
  act on identity and role claims that it cannot verify against the IdP,
  with a signing key every admin can use, and that code would look like
  authentication and survive as one. A tier secret carries one fact (which
  entry was admitted), names no person and no role, and is replaced, not
  upgraded, by a verified token.
- **Deriving the tier in the Pipe from `__user__` groups.** Rejected: the
  Pipe would assert a role, and a Pipe change could move a user between
  tiers with no stored grant to audit.
- **One agent Deployment per tier.** It would keep each tier's caller
  credentials in separate pods. Rejected for now: every tier secret still
  sits in the one Open WebUI pod, so the gain is small for a doubled
  workload. It remains open if a tier's source owner requires it.
- **Keeping the all-roles rule.** The status quo and the fallback: it stays
  in force with no tier configured.

### Build impact

- **The Pipe entry, chart switches and render guards (D10 step 4)** grow:
  the tier block and its operator keys, one entry per tier, the entry-to-
  secret map in the Pipe (no new Pipe parameter, no state), the agent's
  tier table and per-request catalogue, T3's refusals, the grant
  registration and drift check, the gating check of T1, and the decoupled
  bridge switch of T10. With no tier configured it must behave exactly as
  the accepted step.
- **The Splunk tool (D10 step 5)** changes shape: the caller credential is
  per tier, the gateway gains the caller-to-profile map with per-profile
  limits and one source token per profile, and the ADR-0015 amendment
  covers profiles. The quota check is per profile.
- **The GitLab tool (D10 step 6)** follows the same pattern, with a
  read-only token and project allowlist per profile.
- Steps 1 to 3 are unaffected, except that the audit line of step 2
  reserves the tier field (absent with no tier).
- New site inputs per tier: the group names, the premise record per source,
  the profile credentials from each source owner, the tier Secrets, and the
  admins' approval for the tier.

### Changing these later

Cheap to change, by configuration and a restart or a registration run: a
tier's groups, its tool list, its approved-admin list, its display text, its
Secrets and bearers (rotation), a profile's scope and limits, and adding or
removing a tier inside the ceiling. Sticky, because something outside the
deployment keeps the value:

- **Tier names.** They are operator keys and chart values, part of the
  extension surface of [ADR-0009](0009-gap-fork.md) §9, so a rename is a
  migration on every site that set one.
- **Tier entry ids in Open WebUI.** Stored chats and stored grants name the
  entry id; a changed id orphans the grant and leaves existing chats on an
  entry that is no longer listed.
- **The caller id string and the audit tier field.** Gateway decision logs
  and audit lines carry `service:rag-agent/<tier>` and the tier label, and
  saved Splunk searches over them match on those strings.

Tier names and entry ids are therefore chosen once, stable and neutral: a
name says nothing about a team, a source owner or a current tool list that
may change (for example `tier-a`, not a group or product name), and the
display text carries the meaning, since it is cheap to change.

### Decided points of this amendment

The maintainer decided all five on 2026-12-03, each as recommended.

| Point | Decision (2026-12-03, maintainer) | Alternative considered | Where it lives |
|---|---|---|---|
| 1 | Open WebUI's stored model grant is the control between tiers on the Docs path, as a bridge, with the drift check and the gating build checks; every admin is entitled to every tier | Wait for the user's own token, with the all-roles rule meanwhile | T1, T6; A3, A4 |
| 2 | Per-group source credentials are profiles inside each gateway, keyed by the tier caller. This is the "new decision" TD7 asks for | One gateway Deployment per tier: no gateway change, more pods, and the agent chooses the credential | T4, T5; A5 |
| 3 | The bridge may serve a tier while the ordinary z/OS read is off, with one RACF scope for all tiers; a second scope stays a new record | Leave ADR-0012 untouched: z/OS stays all sign-ins or off | T10; A7 |
| 4 | Chat sharing in chart values is refused while any tier is configured | Allow sharing and accept the cross-tier residual under the runbook rule | T3, T7 |
| 5 | The revocation window is at most 8 hours for a removed group member (whether ending the sessions shortens it is a build check, T11), and the ceiling is 4 tiers | A shorter session for every user (a default change with its own concern); a higher ceiling | T2, T11 |


## Amendment: site search templates offered to the agent

- **Status:** proposed, pending the maintainer. Accepting it enables nothing: no template is
  offered to the agent until an operator marks one, and with none marked every prompt, response,
  log line and gateway listing is byte-identical to the build before it. It **amends** this
  record's status note of 2026-12-10 and D3's row for the Splunk template search (X32), and
  [ADR-0015](0015-splunk-gateway-over-splunk-mcp.md)'s status note of 2026-12-10 (X33); it relies
  on D3's rule on tool descriptions (X34). It is written on the per-source code of this record
  (`config.TOOL_RESEARCH_TOOL_SOURCES`): the gateway's configuration is where a template is
  marked, and the agent's start-up read of the gateway's listing is where it is offered.
- **Why.** The repository's four SMF templates answer only what the release foresaw. A site's
  operators know its indexes, fields and macros, and a question that needs several feeds took
  several searches, each spending one of D2's two Splunk calls. An operator template that reads
  them in one search answers in one call, without a release.

### Decision (S13)

1. **Opt-in per template.** ADR-0015's operator templates (typed parameters, the template lint,
   allowlisted macros, the index allowlist, the scope the gateway writes) are served to the agent's
   caller only when the template's `offer_to_agent` is true; the default is false, and nothing
   else changes for a template without it. The mark is the operator's record of the premise that
   every user of this mode may read whatever that template can return: this mode's audience can
   differ from the Team models' for the same index. The Team-model caller's listing and calls are
   unchanged, mark or no mark.
2. **Bounds, checked when the gateway's configuration is loaded.** A marked template has
   parameters of the identifier, enum and integer kinds only and no index parameter; at most 6
   parameters, an enum at most 16 values; a description of 1 to 300 and parameter descriptions of
   at most 120 printable ASCII characters, with no backtick, angle or square bracket, that the
   agent's frame neutraliser leaves unchanged; a name no repository template has; a macro call only
   while unverified macros are not allowed, so ADR-0015 D9's start-up check has read and linted
   every macro the template reaches; and one example argument set valid for its parameters, window
   and rows. At most 12 templates are marked. A
   marked template outside the bounds is a configuration error: the gateway does not start (exit 2,
   `config_error`, the field named and no value).
3. **The agent reads them at start-up**, with the SMF templates, from the gateway's listing for its
   caller: name, description, input schema and the template's window and lag (`_meta`), fixed
   until restart. A listed template the agent cannot represent is not offered; the start-up line
   `tool_research_splunk_site_templates` counts the offered and the not offered once. The others
   stay.
4. **One action.** The model names a template and its parameters through `splunk_search` and never
   writes a search; the gateway composes it (ADR-0015 D2). A site template also takes `earliest`
   and `latest` (relative times inside the template's window) and optionally `rows` inside the
   gateway's cap. A value outside its kind is `invalid_arguments` with no call. D2's Splunk ceiling,
   the row and byte caps, the timeout, pacing (D6) and ADR-0015 D3, D6, D8, D9 and D10 apply
   unchanged.
5. **The description** is operator configuration, which D3 already allows in a tool description
   (X34). The agent shows it under a fixed heading that says the site's operators wrote it, after
   checking it again against the same bounds; it is never text from the search platform. One fixed
   sentence asks the planner to prefer the one template that answers in the fewest searches.
6. **One search, several data sets.** A template may read several allowlisted indexes and return
   rows of more than one kind, with a column that names the kind. The lint still forbids
   subsearches. The row and byte caps are unchanged and a cut result says so; the template's author
   summarises and caps per kind inside the pipeline.
7. **Freshness** is the template's own `lag_s` key (optional): when the window's end can lie
   inside it, the observation and the ledger say the end of the window may be incomplete.
8. **Ledger and audit** name the template and the window only (`<template> earliest=E latest=L`),
   never a parameter value; the response's `window_days` is null for a site template.
9. **Qualification (D8).** The release carries scripted rows for the shape (one feed with its lag,
   a composite over two feeds, a refused value, a hostile row, a cut result), run under an agent
   whose fixture gateway marks its own templates. The gateway's site probe runs each marked
   template's example once, paced, and records counts and a verdict in the shared receipt form
   (names only in the site-private block).

*Not built, pending a later change:* the per-template question of the site qualification command
(one generated question per template, passing when the action names it with the example's values),
and a site-template wording of the answer prompt's Splunk extension (it still names SMF records).

*Alternatives considered:* offering every operator template to the agent (rejected: audiences differ,
and a template written for another caller may have parameters or a description this stage cannot
bound); templates only in the release (rejected: field names, macros and useful combinations are a
site's knowledge, and a release per search is the cost this amendment removes); a second action for
site templates (rejected: two ceilings and two descriptions for one kind of call); a gateway feature
that caps rows per kind (rejected for now: the template's own pipeline can do it).

### Guarantee and what establishes it

| Guarantee | Established by | Who can change it | Valid for | Required evidence |
|---|---|---|---|---|
| G19. The agent is offered a site template only by its operator's mark, and only inside the bounds | The gateway's configuration check at its start-up; the agent's read at its own | The operator, through the gateway's configuration and a restart | Per process | Tests that an unmarked template is not listed for the agent's caller and a call naming it is refused, that a marked template outside the bounds stops the gateway's start, that a listed template outside the bounds is not offered by the agent, and that with no mark every prompt byte is unchanged |

### Clauses relied on, confirmed or amended

| # | Where | Clause | Effect |
|---|---|---|---|
| X32 | This record, status note of 2026-12-10, and D3's row for the Splunk template search | "`splunk_search`: four fixed SMF templates through the Splunk gateway" | **Amended**: the fixed templates, and the site templates an operator marked. The row is otherwise confirmed: the model supplies a template name and typed parameters |
| X33 | ADR-0015, status note of 2026-12-10 | "It is served only the four fixed SMF templates" | **Amended**: also the operator templates marked for it, each under D2, D3 and D9 unchanged |
| X34 | This record, D3 | "Tool descriptions shown to the model are repository text or operator configuration, never source output." | **Confirmed** and relied on, with bounds added |
