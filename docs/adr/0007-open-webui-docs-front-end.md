# ADR-0007: Open WebUI as an optional, single-replica docs front end

- **Status:** accepted (maintainer, 2026-10-24);
  superseded in part by [ADR-0008](0008-open-webui-main-docs-platform.md)
  (default-on, release gates; the conditions below stay); amended by
  [ADR-0010](0010-team-tools-on-open-webui.md) for team tools (the decision
  paragraph, V2, R2, one no-go item and the framework reading, as its table
  lists); amended for chat folders (V1, E1, S2, S3). V2 wording
  amended for the docs Pipe's answer-depth entries (maintainer
  decision 2026-11-16). Amended for pasted images in temporary chats
  (maintainer decisions 2026-11-17: V1, V2, V3, E1, S2, S4).
  Amended by [ADR-0013](0013-research-mode.md) D5 (maintainer decisions
  2026-11-20) for one docs Pipe entry that is not an answer depth (V2).
  Amended by [ADR-0017](0017-tool-directed-research.md) (accepted
  2026-12-03, enables nothing): the framework reading below, one more docs
  Pipe entry (V2), and the audit tag's use for each tool of its stage (V2,
  R3).
  Amended by [ADR-0018](0018-retire-operator-console.md) (accepted 2026-12-03):
  the console is retired, so it is no longer the fallback, the HA path or
  the front end that remains after a no-go; there is no UI fallback, K1
  yields an API-only deployment, and the ADR-0004 amendments below lapse
  with ADR-0004.
  Accepting this record does not enable anything: the chart component stays
  off by default (superseded by ADR-0008: default on), and a site enables it only after every condition below
  passes. Amends [ADR-0004](0004-operator-console-htmx.md) and
  [ADR-0005](0005-answer-feedback-data-boundary.md) as stated below.
- **Context:** the maintainer wants one team-owned front end with SSO and
  group-scoped capabilities (request, 2026-10-24). This record covers only the
  first step, a docs-only pilot for at most 100 users. Open WebUI fits the
  docs half only as a thin client of the agent. As shipped, it conflicts with
  several rules. It embeds its own RAG and vector store, and its official image
  runs as root. It phones home unless configured not to, and an offline flag
  alone does not block egress. It keeps chats server-side with no retention
  setting and no encryption at rest, and admins can read every chat. Its
  licence is BSD-3 plus a branding clause, which is not OSI-approved. Security
  fixes land only on its latest release, and High advisories arrive every few
  weeks. Connected to the agent directly, its requests can fail the strict
  request schema (`extra="forbid"`), its background task calls reach the agent
  as full answers, and the verification state is lost.
- **Decision:** with a default-off chart flag, deploy one pinned Open WebUI
  replica that serves the documentation corpus to signed-in employees. It
  serves it only through a repository-owned Pipe over the agent's streaming
  `/v1/chat`. The pilot must first pass the conditions below in an offline
  Kind trial, recorded in `docs/records/`. The console (ADR-0004) stays
  the supported fallback and the HA path, frozen to fixes. Retiring the
  console needs its own later ADR. Team tools (Splunk, mail, GitLab) are a
  separate track with their own ADR, likely on a separate instance. This
  instance holds no tool, tool server or model connection.

## Conditions (each is a check; one failure blocks enablement)

The trial and every pin import (P1) record evidence for each condition. A
condition is met only when Open WebUI behaves as stated. Proof that a setting
exists does not count. The environment wins at every start
(`ENABLE_PERSISTENT_CONFIG=False`). Two residuals remain. A live admin edit
applies until the next restart. Admin-created Functions, models and valves are
not environment configuration. The mitigation is that only the hash-checked
Pipe is provisioned and the admin role is limited to the team.

- **C1 Admin edits do not survive a restart.** The trial changes a setting in
  the admin UI, restarts the pod and shows the environment value back in force.
- **V1 No second vector-store content.** The image is the upstream slim
  variant, with no vector-store URL configured. Built-in RAG, Knowledge, chat
  uploads, memories, notes, web search, the built-in knowledge tools, the code
  interpreter and code execution are all off. Open WebUI is never pointed at
  this repository's Qdrant. Proof: a battery of refused upload, knowledge and
  memory attempts, then an inspection of the data directory. It must contain
  no vector-store directory or file, and no uploaded files. A non-empty store
  is an acceptance failure.
  **Chat folders** are on to organise a user's own chats. A folder
  carries a system prompt, knowledge entries, default models, an icon and a
  background image (v0.12.3 `routers/folders.py`, `utils/middleware.py`).
  None of them reaches the vector store or the agent. The system prompt
  becomes the system turn at `messages[0]`, which the Pipe drops (Pipe tests
  pin the inserted, merged and list-content shapes). Knowledge entries
  (files, collections, notes) resolve to nothing because none can exist:
  uploads, knowledge and notes are off and E1 refuses their routes. The same
  holds when a chat outside the folder attaches it through the `#` or `@`
  picker. Admins skip v0.12.3's folder-entry access check
  (`get_accessible_folder_files`), so for them E1 alone keeps the entries
  empty. The only model a folder default can name is the Pipe. Pending
  acceptance step (not yet in the battery): a folder with a system
  prompt and a knowledge entry, then a chat in it; the agent request holds
  user and assistant turns only, and the data directory is unchanged.
  *(Amended 2026-11-17.)* **Pasted images** (off by default)
  travel inline as data URLs in temporary chats only. Nothing reaches the
  file store or a vector store, and nothing is stored: v0.12.3 builds a
  temporary chat's image part in the browser and makes no `/api/v1/files`
  call; uploads stay off. The battery adds an image paste in a temporary chat
  and an unchanged data directory.
- **V2 Answers only through the agent.** Open WebUI holds no gateway or LiteLLM
  key. It has no OpenAI or Ollama connections, so the default connections are
  off. Direct connections, user-created models and user Tools/Functions are
  off, and the Pipelines server is not deployed. The only models are the docs
  Pipe's entries: one Function, whose answer-depth entries Open WebUI lists as
  models `mainframe_rag_docs.<depth>`, each answering only through the agent
  (maintainer decision 2026-11-16).
  *(Amended by [ADR-0013](0013-research-mode.md) D5.)* One more entry that is not
  an answer depth, `mainframe_rag_docs.research`, is listed only while research
  mode is on. One chart value, default off, sets both the agent's switch and the
  Pipe's environment switch. The entry answers at the standard depth and sends the
  agent's per-request research field; the agent, not the Pipe, plans and runs the
  bounded follow-up searches and reports only their count. Off, the entry is not
  listed and every request is unchanged. A stored chat that names the entry after
  the switch goes off falls back to the default entry (ADR-0013 point 13). Its Functions are repository files installed by the deploy step, with
  their hash checked against the repository. Community Functions and
  frontmatter pip installs are refused. Task features (titles, tags,
  follow-ups, autocomplete, query generation) are off. The Pipe also answers
  any Open WebUI `__task__` call with fixed text and never forwards it to the
  agent.
  Functions can read tokens: any Open WebUI Function may declare
  `__oauth_token__` and receive the user's access and ID tokens (Kind trial).
  So **only the hash-checked docs Pipe may exist**: the installer installs
  nothing else and refuses (fails the deploy with fixed text) when any other
  Function is present, and the Pipe never declares `__oauth_token__`,
  `__request__` or any `__user__`-style parameter it does not use; a test
  inspects its `pipe()` signature. A new parameter is a recorded decision.
  *(Amended by [ADR-0012](0012-zos-dataset-read-pilot.md) D3(d).)* `__user__` is recorded for one more use: while the Pipe's z/OS
  audit switch is on (the chart turns it on exactly when dataset reads are on; keeping it
  a separate switch is pending a maintainer decision), the
  Pipe sends a keyed HMAC of the user id as a non-authorizing audit header
  ([construction](../agent.md#openwebui-docs-pipe)); the id, name, email and
  tokens never leave it.
  *(Amended, maintainer decision 2026-11-16.)* With
  ratings on (`openwebui.ratings.enabled`; off by default until the answer-quality features were turned on by default, which
  turned it on wherever the feedback store is on, maintainer decision
  2026-11-16; an explicit false or `OPENWEBUI_RATINGS_ENABLED=false` keeps it
  off), the repository Function set is the
  docs Pipe plus the repository rating Action (`rating_action.py`): two message
  buttons that post a rating to the agent's `/v1/feedback` (ADR-0005). Each
  Function is hash-checked. The Pipe's expected hash comes from the deploy
  step, and the Action's is a constant of the installer, pinned by a test to
  the repository file. The installer makes the Action active and global, and
  it removes the Action when ratings are off. It still refuses every other
  Function. The Action declares only `body`, `__id__`, `__event_emitter__`
  and `__event_call__`; a test pins its signature. It emits only toasts and
  an input prompt, which Open WebUI does not save, and returns nothing. It
  makes no model call and calls no host but the agent. With ratings on, the
  Pipe ends each completed answer with an "Answer reference" line carrying
  the agent's request id. That line is the only message field the Action can
  read, and the Pipe drops it from the history it sends back. Agent requests
  still equal user turns: a rating is not an answer request.
  Proof: over a multi-turn trial, agent requests equal user turns.
  *(Amended 2026-11-17.)* With pasted images on, the agent makes
  one extra reasoning-model call per image (its reading feeds retrieval);
  images still reach a model only through the agent.
- **V3 Contract fidelity.** The Pipe sends exactly the agent's `ChatRequest`
  shape. It renders validated citations with their supplied excerpts as source
  events, and it shows `verification_state` and the script-review warning.
  The Pipe maps every stable agent error code to a fixed user-visible text
  defined in the Pipe, with no agent or upstream text, and that table is
  tested. An error frame, or a stream with no final frame, shows a fixed
  "incomplete" banner. The Pipe never
  yields exception or upstream text. The fixed-error rule binds this
  repository's surfaces. Open WebUI's own error texts are accepted as
  third-party behaviour, and the trial shows that no agent or upstream text
  passes through them. The Pipe is stateless. It does no retrieval, prompt
  assembly, tool planning or LLM calls of its own.
  *(Amended 2026-11-17.)* With pasted images on, the Pipe also
  forwards the latest user turn's image parts (`data:image/` URLs only) in
  the `ChatRequest` content-part shape; the request is no longer text only.
- **R1 Non-root.** The pod is admitted under `restricted-v2` with an arbitrary
  UID: non-root, ALL capabilities dropped, RuntimeDefault seccomp and no
  privilege escalation. There is no `anyuid` and no root. Writable paths are
  explicit mounts: the data PVC plus `emptyDir` volumes. The secret key and
  OIDC client secret come from operator-created Secrets. The image is the
  upstream slim release plus one derived layer that changes only ownership
  and permissions (maintainer, 2026-10-24). The layer is built in the
  connected factory, with no source change and no Node build. Both digests are
  pinned and recorded: the deployed derived digest and its upstream base.
- **R2 Offline, zero egress.** Offline mode is on. The version check,
  community sharing, model downloads, STT/TTS and the Pyodide CDN path are off.
  An egress-deny NetworkPolicy allows only the agent Service, cluster DNS and
  the IdP. The control is the policy, not the offline flag. Proof: 0 egress
  attempts behind the Kind egress boundary, and no external fetch from the
  browser.
- **E1 Unenforced endpoints are blocked before the pod: an allow-list.**
  (Maintainer decision 2026-10-24.) Open WebUI v0.12.3 disables
  some features in its UI only, not in the route handler: `POST /api/v1/files/`
  stores uploads with uploads off, the `retrieval/process/*` routes check no
  feature flag, and knowledge and audio rest on permissions that admins bypass.
  A router path match cannot close this: it matches the raw path, and the server
  decodes percent-encoding before routing (`/api/v1/%66iles/` and
  `/api/v1%2Ffiles/` reach the handler). So the pod runs a pinned
  `nginx-unprivileged` sidecar as its only listener, Open WebUI listens on
  `127.0.0.1:8080`, and nginx serves an **allow-list** matched on its decoded,
  normalised `$uri` (`merge_slashes on`); everything else gets a fixed 403. The
  request line is forwarded unchanged so nginx and uvicorn decide on the same
  path. The list is the Docs pilot's need: the SPA shell and assets, sign-in
  and the OIDC callback, socket.io, health, chats, models, the Pipe's chat
  completions, the account and admin APIs and the Pipe installer's
  `/api/v1/functions`, chat folders (the `/folders/<id>` page and the
  folder API by id) without the folder grant route `/access/update` or the
  shared-folder list `/shared`, plus, with ratings, the
  rating Action's
  two buttons `/api/chat/actions/mainframe_rag_rating.(up|down)`, rendered
  only while ratings are on (the handler is server-enforced: an active Action
  the model surfaces). Shared prompts (maintainer decision 2026-11-16):
  users read the repository's `/` commands through `GET /api/v1/prompts/` and
  cannot create or import a prompt (both permissions pinned off). The prompt
  installer runs in the pod; its list and write paths are admitted only from
  the pod's loopback source, so no Route client reaches a prompt write. The
  admin API key is honoured only on `/api/v1/functions` and `/api/v1/prompts`.
  **Re-audited on every import (P1)**: list each router's
  handlers, sort them into server-enforced and UI-only, and re-run the browser
  trace; a path is added deliberately, never by default. Proof: the nginx
  config test runs the real pinned image against every encoded variant, and the
  site curl checks in `docs/deploy.md` return a refusal for each. The remaining
  browser-trace completeness of the list is an item for the second Kind trial run.
  *(Amended 2026-11-17.)* Pasted images add no route. While they
  are on, the exact path `/api/chat/completions` gets its own body cap
  (55m) in a location that repeats the allow-list check and every directive
  of `location /`; with them off the config is unchanged.
- **R3 Identity.** Login is OIDC against the identity team's IdP (AD FS, with
  Keycloak also in use). Every employee signs in with a personal account.
  Groups and the admin role come from IdP claims. The local login form,
  signup, password auth and trusted-header auth are off. Sessions expire in
  hours, not the four-week default, because without Redis a sign-out does not
  revoke a session. Open WebUI is exposed only through its own Route, with
  re-encrypt TLS and a Service CA certificate. The Route-exposure preflight
  refuses any other Route in front of its Service. The agent stays anonymous
  to Open WebUI users, which is safe because the docs corpus is read by
  everyone. *(Amended by [ADR-0012](0012-zos-dataset-read-pilot.md) D3(d).)* While the Pipe's z/OS audit switch is on (the chart turns it
  on exactly when dataset reads are on; keeping it a separate switch is pending a
  maintainer decision), each call carries a
  pseudonymous audit tag (keyed HMAC of the Open WebUI user id); it authorizes
  nothing and is safe for z/OS reads only while ADR-0012 E3's premise holds. Residual, accepted by the maintainer 2026-11-16: v0.12.3 lets an
  admin grant the no-auth "anyone" read on a chat share link, or turn open
  sharing on for a group in the admin UI (group permissions combine
  most-permissive over the chart's defaults), even with open sharing off.
  Such a link opens without sign-in for anyone who can reach the Route. The
  proxy cannot tell a signed-in request apart, so the bound is the admin role
  limit (S3).
  Scopes include `groups` and `offline_access`: without a refresh token Open
  WebUI deletes the session near expiry and may fall back to an older
  session's token, so the IdP must permit the refresh scope (the real IdP
  refresh path is an item for the second Kind trial run).
- **S1 Storage.** The pod runs one replica with a `Recreate` rollout, a single
  worker and SQLite. Its data lives on a kept RWO block PVC, never NFS:
  validate refuses an NFS-named class, as for the other writable volumes,
  and site acceptance confirms block semantics.
  Multiple replicas (Postgres plus Redis) need a new ADR.
- **S2 Bounded history.** Chat retention is **30 days** (maintainer,
  2026-10-24). A repository-owned scheduled purge enforces it. It deletes the
  chats, messages, shared snapshots and files whose last update is older than
  30 days. It then reclaims the freed database pages, so the text is gone
  from the file. The pattern is ADR-0005's scheduled feedback purge: failures are retried and
  counted and are never reported as success. Proof: the stored rows are gone,
  then the next ordinary chat succeeds. Users may delete their own chats. Admin
  export is off. Chat share links are a site value, off by default;
  the chart sets the default user permissions, and an admin can still change
  a group's permissions in the admin UI (see R3). A link stays inside the
  instance: it opens only after sign-in, for its owner and the users or groups
  the owner grants, or every signed-in user when the site allows it. The
  no-auth "anyone" grant is off in the default permissions (see R3 for what
  an admin can still do), and community sharing stays off. A share is a
  separate snapshot copy (`shared_chat` in v0.12.3), unless the owner picks
  v0.12.3's "continue" mode: grantees then read and write the owner's live
  chat, which stays under the owner's retention (accepted by the maintainer
  2026-11-16). The purge deletes a snapshot
  with its chat, and on its own once the snapshot is older than 30 days even
  while the chat lives on; that chat is left unshared, with its share grants
  removed. Temporary chats are never saved: v0.12.3 writes no chat row for a
  temporary chat id (source reading; live proof is the combined Open WebUI
  feature acceptance). A site may enforce them; the server then refuses to create or
  import a chat for every non-admin user. Admins are exempt, and a chat saved
  earlier can still be continued and stays until the purge.
  Folder sharing is off too
  (`USER_PERMISSIONS_FOLDERS_ALLOW_SHARING=false`). v0.12.3 does not check
  that permission on the grant route, so E1 refuses
  `/api/v1/folders/{id}/access/update`, the only writer of folder access
  grants. With no grant, a folder and its chats stay visible to the owner
  only (and to admins, S3). **Stale folders are purged** (maintainer
  decision 2026-11-16). A folder goes when three things hold after the
  run's chat deletions. Its own `updated_at` is known and older than the
  window: a folder of unknown age (NULL) is never purged, as in the chat
  and file purges (maintainer decision 2026-11-16). No row of any
  table names it in `folder_id`: `chat` in v0.12.3, and also `automation`,
  so a folder an automation names stays (maintainer decision 2026-11-16). No folder names it as `parent_id`. Leaves go first and the run
  repeats until none is left, so a stale nested chain goes in one run.
  Deleted folders count
  as `folders` and arm the same scrub. In v0.12.3, renaming, editing
  settings, moving, expanding or collapsing a folder refreshes its age;
  filing or removing a chat does not. A folder in use, and each of its
  ancestors, keeps its name, system prompt text, icon and background image
  (a data URL in the row) until it is unused and aged or the user deletes
  it. These also stay in PVC backups under S3. A `parent_id` cycle never
  becomes a leaf and is kept. v0.12.3 refuses to file a chat under a folder
  that no longer exists (`has_folder_write_access`).
  *(Amended 2026-11-17.)* Pasted images change nothing here:
  they are accepted in temporary chats only, which are never saved. If
  saved-chat images come later, the purge already covers
  `uploads/` (aged file rows, files of purged chats, orphans); that option
  needs its own amendment.
- **S3 Protected copies and admin access.** PVC backups hold manual excerpts
  and pasted incident text. They are protected records that never leave the
  enterprise. They follow the same 30-day window: the purge job also removes
  backups older than 30 days. Admin chat access is off, but that toggle only
  hides chats in the UI. Admins, in-process Functions and anyone with access
  to the PVC or the DB can still read them. Given a folder id, the folder API
  also lets an admin read and change any folder's settings, list its chat
  titles, add subfolders, and delete it with its chats. This is an
  accepted residual, kept small by limiting the admin role to the named
  owners through an IdP group.
  Encryption at rest, if required, comes from the storage class, because Open
  WebUI provides none. The maintainer, as corpus owner, accepted chat
  content on the PVC and in backups under these rules (2026-10-24). If that
  acceptance is withdrawn, the no-go item below applies.
- **S4 No content in telemetry.** The log level is INFO or higher, and the
  audit level never records request or response bodies. A canary scan of the
  container logs finds 0 hits.
  *(Amended 2026-11-17.)* With images on, the scan adds an image
  canary: a pasted image showing a canary string, which no container log
  may contain.
- **L1 Licence.** The branding stays unmodified: no custom name, logo, theme
  or injected CSS. The licence permits that at any user count. Users are
  capped at 100. The maintainer signed off as repository owner on 2026-10-24.
  The sign-off covers internal use with the Open WebUI branding unmodified, at
  an expected 100 users or fewer. Like the other
  [owner decisions](../licensing.md#owner-decisions), it is a maintainer
  disposition, not a legal approval. It is recorded in the inventory, bound to
  the pinned digest, when the image is pinned. Any rebrand needs a new decision
  and either written permission from the copyright holder or an enterprise
  licence.
- **P1 Patch policy.** The owner is the maintainer (yonatan895, 2026-10-24).
  About monthly, an agent prepares the import of the latest upstream release:
  the import PR plus the qualification run. The maintainer reviews it, merges
  it and loads the bundle. Security fixes land only on the latest release, so
  staying on an old pin means accepting published vulnerabilities. Each import
  is a dedicated pin-bump PR. It re-runs every condition above, captures Open
  WebUI's request body against the Pipe, and upgrades a copy of the PVC. Open
  WebUI migrates its schema at startup, so the pre-upgrade snapshot is kept
  for rollback. Switch-off trigger: the rollback flag (K1) disables Open WebUI
  if no qualified import exists 14 days after a published High or Critical
  advisory affecting the pinned version (maintainer, 2026-10-24).
- **K1 Rollback by one flag.** Turning the chart flag off removes Open WebUI
  and keeps its PVC. With the flag off, the render is byte-identical to the
  render without Open WebUI. The agent and the console are untouched. The
  limits: Open WebUI chats cannot move into the console, and a migrated DB
  rolls back only through the pre-upgrade snapshot.

## No-go conditions

Any one of these, from the trial, site acceptance or an owner's refusal, stops
the pilot. The console remains the only supported front end.

- It cannot run under `restricted-v2` with an arbitrary UID without `anyuid`
  or root.
- An egress attempt or runtime download remains that configuration cannot
  remove.
- The vector store cannot be kept provably empty.
- A model other than the agent becomes reachable, or a background LLM call
  cannot be switched off.
- The Pipe cannot preserve citations, abstention and the verification state.
- Retention cannot be enforced, or the security or corpus owner refuses chat
  content on a PVC and in backups.
- The Route cannot meet the documented pin and Secret checks.
- The IdP cannot supply OIDC group claims.
- The licence disposition is withdrawn, or a rebrand becomes necessary
  without written permission or an enterprise licence.
- The console fallback is not kept.

## What changes in ADR-0004 and ADR-0005

- **ADR-0004 non-goal 2 (no secondary backend service): amended.** The
  optional Open WebUI deployment is a second front end and a client of the
  agent. It runs in its own pod in the release namespace, not alongside the
  agent.
- **ADR-0004 non-goal 3 (no server-side session DB): amended for Open WebUI
  only.** While the flag is on, Open WebUI stores its users' chats under S1 to
  S3. The console still keeps its history in browser `localStorage`, and the
  agent pod stays stateless.
- **ADR-0004 non-goal 4 and §3 (OAuth ingress): amended for Open WebUI only.**
  Open WebUI authenticates users itself through OIDC (R3). The console Route
  keeps its oauth-proxy sidecar.
- **ADR-0004 §4 CSP: does not extend to Open WebUI.** Its HTML/artifact
  preview and code execution stay off. Whether security headers can be added
  is a trial item.
- **Unchanged:** non-goal 1 (no Node in our images or packaging). The upstream
  image is a third-party artifact, as OpenObserve is under ADR-0006, and a fork
  stays excluded. Also unchanged: non-goal 5 (no
  remote assets, R2), the reasoning-model-only rule (V2) and §2 for the
  console.
- **ADR-0005 decision ("only in the feedback store"): amended.** Open WebUI
  chat history may hold question, answer and excerpt text as user session
  state under S1 to S4. It is not a quality-record store. Open WebUI's
  built-in ratings and evaluations are off. Answer records still reach the
  feedback service through `/v1/chat` as before. Open WebUI ratings wait for a
  UI-agnostic rating route, which would amend ADR-0003's POST set. Telemetry
  still holds no content. *(Amended, maintainer decision 2026-11-16:
  that route is `/v1/feedback`, and the repository rating Action posts to it
  (V2). Ratings are stored only by the feedback service, with no rater
  identity: ADR-0005 D5 stays deferred. Two residuals are accepted with the visible
  "Answer reference" line: Open WebUI's chat history holds the reference next
  to the chat owner, a de facto attribution path for an operator with
  database access; and ratings are unauthenticated, so a user who knows an
  answer's request id can replace its rating.)*
- **Reading of "no LangChain / second vector DB / new orchestration
  framework":** these rules bind this repository's code, dependencies and
  answer path. A pinned, unmodified third-party image may contain such
  libraries only while their features are off and outside every answer path
  (V1, V2), as with OpenObserve (ADR-0006). Amended by
  [ADR-0010](0010-team-tools-on-open-webui.md): Open WebUI's built-in tool
  loop is on for Team models only, under the limits its table lists.
  Amended by [ADR-0017](0017-tool-directed-research.md) (maintainer decision
  2026-12-03): the rule forbids a general-purpose orchestration dependency
  or layer; it does not forbid one fixed stage of this repository's own code
  on the answer path. That stage stays within pinned limits: one module and
  one loop of fixed shape; no new dependency, tool registry or dynamic
  loading; no model-chosen endpoint, parallel call, sub-agent, cross-request
  memory or background work; every ceiling a constant in code; and no change
  to a request that does not ask for it. Changing a limit is a new decision
  record.

## Where a customization goes

Work down the list and stop at the first home that fits:

1. **The agent**, which is mandatory for anything that decides what is true,
   allowed or recorded: grounding, refusals, the verification state, limits,
   error codes, efforts, storage and ratings. It is preferred whenever a front
   end only displays API data.
2. **A repository-owned Pipe or Filter**, pinned and hash-checked. It only
   adapts request shapes or renders data the agent returns, uses documented
   extension points, is stateless and is small enough to unit-test.
3. **A fork or patch, avoided.** It is considered only for a security or
   data-handling property that neither 1 nor 2 can deliver. It needs its own
   ADR, because it requires a Node build (ADR-0004 non-goal 1), voids the
   licence decision and adds a rebase on every pin import.
4. **Console only, or dropped.** The console keeps the no-JavaScript path,
   browser-only history, the themes, the accessibility contract, the
   reasoning-effort selector, the Markdown export with its handling banner,
   and ratings.

## Considered options

- **Console only.** It gives no SSO or group-scoped front end.
- **The agent as a plain OpenAI connection.** This breaks on the strict
  request schema, sends task calls to the agent and loses the verification
  state.
- **The knowledge MCP tool behind a general model.** This bypasses citation
  validation and abstention.
- **A rebranded fork.** It needs a Node build and enterprise licensing.
- **High-availability Open WebUI.** It adds new stateful dependencies.

## Consequences

- The front end becomes a single point of failure. The console stays the HA
  path. *(Amendment, ADR-0018, accepted 2026-12-03: there is no HA path and
  no UI fallback; front-end HA needs its own ADR.)*
- A second content store and a monthly re-qualification are recurring costs
  that P1 owns.
- Enabling the pilot takes the packaging/deploy, HTTP/lifecycle and release
  rows of [live-stack](../live-stack.md#verification-minimums), plus a Kind
  front-end lane.
