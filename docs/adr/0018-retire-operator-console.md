# ADR-0018: Retire the operator console

- **Status:** accepted (maintainer, 2026-12-03), with decisions D1 to D6
  decided as recommended (see "Maintainer decisions"). Accepting it removes
  nothing by itself: the console stays in the tree, and ADR-0004's rules
  describe it, until each removal step ships. One release gate is open: the
  site's `AGENT_ROUTE` state is confirmed before the Route removal ships
  (D2). It supersedes
  [ADR-0004](0004-operator-console-htmx.md) and amends
  [ADR-0003](0003-zowe-mcp-read.md),
  [ADR-0005](0005-answer-feedback-data-boundary.md),
  [ADR-0007](0007-open-webui-docs-front-end.md),
  [ADR-0008](0008-open-webui-main-docs-platform.md),
  [ADR-0010](0010-team-tools-on-open-webui.md),
  [ADR-0012](0012-zos-dataset-read-pilot.md) and
  [ADR-0013](0013-research-mode.md) as listed under "Amendments"; each of
  those records carries a note. The record changes no code, chart or root
  rule.
- **Context:** Open WebUI is the main docs platform (ADR-0008). ADR-0008
  item 5 kept the console as the "supported fallback and HA path", frozen to
  fixes, and said retiring it needs its own ADR. The maintainer's direction of
  2026-12-03 is that the console path is no longer used and should be retired
  together with its tests. The console still costs every release: a browser
  lane with a pinned Chrome, about 3,000 lines of console-only tests, an
  OAuth sidecar image with its own pin, licence row and bundle member, two
  operator keys, and a second external Route contract that every deploy
  classifies and verifies.
- **Decision:** Remove the operator console, its `/ui` routes, its OAuth
  Route and sidecar, and its tests. Keep everything the agent API and Open
  WebUI use. Record that there is no second front end and no UI fallback.
  Removal runs in the order under "Removal order"; each step is green alone.

## What is removed

Counts are from the tree this ADR was written against. "Mixed" files keep
their other content.

| Area | Removed whole | Mixed files that lose console lines |
| --- | --- | --- |
| Agent source | `src/mainframe_rag/webui/` (17 files: routes, 2 templates, JS, 2 CSS, vendored htmx, 6 IBM Plex fonts, 2 licence texts, checksums; about 3,700 text lines) | 9: the router mount and console metric guard in `agent/app.py`, `Settings.ui_enabled` and two comments in `config.py`, the `console` endpoint in `agent/metrics.py`, and comments or docstrings only in `agent/answer_core.py`, `agent/answer.py`, `agent/sse.py`, `feedback/__init__.py`, `feedback/client.py` and `feedback/store.py` |
| Tests | `tests/test_webui.py`, `tests/console_browser_contracts.py`, `tests/helpers_console_browser.py` (3,044 lines) | about 50, mostly Route, sidecar and `UI_ENABLED` cases in the airgap, chart, map-values, metrics, tracing and feedback suites, plus their entries in `tests/unit-durations.json` and `tests/fixtures/extension-surface.json`, the `_FEEDBACK_OUTCOMES` import in `tests/test_feedback_agent.py` and the `asset:ibm-plex` pin in `tests/test_license_inventory.py` |
| Chart | `templates/route.yaml`, `templates/serviceaccount.yaml` | 7: the `oauth-proxy` sidecar, its volumes and ServiceAccount use in `agent-deployment.yaml`; port 8443 and the serving-certificate annotation in `agent-service.yaml`; the 8443 rules in `networkpolicy.yaml`; `ui.enabled`, `route.enabled` and `images.oauthProxy` in `values.yaml` and `values.schema.json`; the Route guard for z/OS reads in `_helpers.tpl`. The Kind values stub `scripts/openwebui/values.yaml` sets `images.oauthProxy` and loses it in the same step, because the schema refuses unknown image keys |
| Operator layer | none | 15 files under `scripts/airgap/`: the `AGENT_ROUTE` and `UI_ENABLED` keys, the OAuth pin and cookie-Secret checks, the sidecar member in pack, load and pod-image checks (the bundle member `oauth-proxy-image.tar` and its MANIFEST fields `oauth_proxy`, `oauth_proxy_digest` and `oauth_proxy_config_digest`), the "enabled" Route classification and the owned-Route exemption in `check_route_exposure.py`, the operator-layer z/OS refusal in `model_config.py`, and the internal `AGENT_ROUTE=false` that `generations.sh` and `ingest.sh` pass (they stop passing it, so the retired-key refusal never fires on the scripts themselves); also the sidecar member in `scripts/gap/release.py` and `scripts/extension_surface.py` with its fixture |
| Other scripts | `scripts/record_demo.py` (drives `/ui`) | 6 probes that use `/ui` as a liveness signal (see "Decisions inside the removal"); the console vendor entry in `scripts/gap/allowlist.py` and the `webui` path rule in `scripts/review_tooling.py` |
| CI | `.github/workflows/browser.yml` | the OAuth image packaging in `e2e.yml`; `UI_ENABLED` and `AGENT_ROUTE` inputs in `taskfiles/` (Verifier-owned) |
| Dependencies and images | the `ose-oauth-proxy` pin in `images.txt` and its licence inventory row; the `asset:htmx` and `asset:ibm-plex` licence rows | `jinja2` and `python-multipart` in `pyproject.toml` and three lock artefacts (`requirements.lock.txt`, `requirements.dev.lock.txt`, `locks/cp314-linux-x86_64.json`); `markupsafe` leaves with `jinja2`, its only requirer. No other importer in `src/`. `pyproject.toml` also loses the `browser` pytest marker and the `mainframe_rag.webui` mypy entry |
| Docs | none (ADR-0004 stays as a superseded record) | about 25: the console contract in `docs/agent.md`, the Route runbook in `docs/install_and_ops.md`, Route reconciliation in `docs/deploy.md`, the console rows in `docs/live-stack.md`, `docs/architecture.md`, `docs/licensing.md` (oauth-proxy, htmx and Plex rows), `docs/metric-contract.md`, the context map in `docs/agent-workflow.md`, `README.md`, `airgap.env.example`, `AGENTS.md` |

## What is kept, and why

- **`/v1/answer`, `/v1/chat`, `/v1/chat/completions`, `/v1/search` and the
  shared answer core.** Open WebUI's docs Pipe and every API client use them.
- **`POST /v1/feedback`.** Open WebUI's rating Action posts to it. Its request
  model and its outcome mapping live in the console module today
  (`UiFeedbackRequest`, `rating_response`) and the agent imports them from
  there. They move to the feedback package first, with the body, status
  codes, fixed messages and store call unchanged.
- **The feedback service, store, report and exchange.** The stored endpoint
  vocabulary keeps the value `console`: records written before the removal
  stay readable, reportable and exportable until retention drops them. No
  new record carries it.
- **`route.destinationCA`, `route.timeoutSeconds` and
  `ROUTE_DESTINATION_CA_FILE`.** The Open WebUI Route renders from them. Only
  `route.enabled` and the objects it gates go.
- **The Route exposure check and the pre-release deletion of an owned
  `rag-agent` Route.** They are what makes the removal fail closed and they
  keep guarding the agent and Qdrant Services afterwards. Today the check
  exempts the owned `rag-agent` Route; step 3 removes that exemption and its
  "OAuth-protected" wording. The check is a snapshot taken by validate and
  deploy (skipped in a dry run), not a render refusal.
- **`charts/mainframe-rag/files/openwebui/proxy.nginx.conf`** and its byte
  pin. It is Open WebUI's allow-list proxy, not a console part.
- **The agent NetworkPolicy and the unauthenticated ClusterIP port 8080.**
  Unchanged.
- **The `console` code-region kind in `ingest/chunk.py`.** It names
  monospaced console output in manuals and is unrelated to the operator
  console. `detect_code_region` and that vocabulary are not touched.
- **The oauth-proxy and jinja2 reference-docs sets** and their licence
  rows. They are corpus content, not console parts; dropping one is a corpus
  decision outside this ADR.

## Decisions inside the removal

Each of these is a choice, not a deletion.

1. **Ratings.** Only `/v1/feedback` remains. `/ui/feedback` and
   `/ui/feedback/form` go with the console. The `rag.feedback.ratings`
   counter keeps its name and labels; its description stops saying "console".
2. **Metric label.** The `endpoint="console"` RED label is no longer emitted.
   `docs/metric-contract.md` drops it in the same change. Dashboards that
   filter on it show an empty series, not an error.
3. **`/ui` as a health probe.** The Open WebUI acceptance lane
   (`console-alongside`, and the rollback check that takes its result),
   `scripts/check_live.py`, `scripts/ci/application_contracts.py`, the local
   stack smoke and the live-stack probes use the console as evidence that the
   agent is up. They are retargeted to `/healthz` and a `/v1/chat` turn before
   the console leaves, so no gate goes red or silently loses its meaning.
4. **z/OS reads guard.** ADR-0012 D3(c) refuses reads when the console Route
   is on, twice: in the chart render and in the operator layer
   (`model_config.py`). With no such Route to render, what forbids the
   counterexample is that the chart cannot render an agent Route, plus the
   Route exposure check at validate and deploy time, which, once its
   owned-Route exemption is gone, refuses any Route to the agent Service,
   plus the unchanged NetworkPolicy guards. Both refusals and their tests are
   replaced by a test that the chart can no longer render an agent Route.
5. **Dependencies.** Dropping `jinja2` and `python-multipart` changes the
   locks, the wheelhouse and the licence inventory. It is its own change
   under the dependency rule, after the last importer is gone.
6. **Browser state.** Console history lives only in each operator's browser
   `localStorage`. It is not migrated. Open WebUI chats are separate and
   unaffected.

## Maintainer decisions (2026-12-03)

All six were decided as recommended. The alternatives stay recorded.

- **D1. No UI fallback.** After the removal there is no second front end,
  also when an Open WebUI gate fails ("High availability"). *Alternatives
  considered:* keep the console frozen; keep `/ui` in-cluster only.
- **D2. The site's Route state is a release gate, not an assumption.** The
  repository does not record whether a site runs `AGENT_ROUTE=true`.
  Gate answer (maintainer, 2026-12-03): he does not think the site currently
  runs the console Route. That is a belief, not a verified fact, and the
  design does not depend on it: the retired-key refusal (D4) stops validate
  and deploy on any non-empty `AGENT_ROUTE` before anything is removed, so a
  site that does run the Route fails closed with the fixed message. The
  release note for step 3 tells the operator to check for an agent Route
  (`oc get route`) before the upgrade, and the result goes into that site's
  release evidence. *Alternative considered:* assume the Route is off
  because the example sets it off.
- **D3. Deploy never deletes the operator's `rag-agent-oauth-cookie`
  Secret; the operator deletes it after the upgrade.** The first deploy
  without the console does not refuse on it: the running pods of the previous
  release still mount it. After a successful rollout deploy prints the exact
  delete command. The next `validate.sh` or `deploy.sh` run refuses while
  the Secret still exists. *Alternatives considered:* refuse before the
  first rollout (it forces the deletion while old pods still need the Secret
  and blocks a rollback); deploy deletes an operator-created object; a
  notice that never becomes a refusal.
- **D4. `AGENT_ROUTE` and `UI_ENABLED` become strict retired keys.** Any
  non-empty value is refused, so every site edits `airgap.env` once.
  *Alternative considered:* tolerate `false`, which needs a second,
  value-dependent retirement mechanism.
- **D5. `deploy.sh` deletes `rag-agent-tls` after the release.** That the
  Secret outlives the Service annotation is not yet proven; step 3 proves it
  on a cluster with a service CA before it is declared ready.
  *Alternative considered:* a runbook step for the operator.
- **D6. One release.** Removal steps 3, 4 and 5 ship in the same release, so
  a site is refused once. *Alternative considered:* one release per step.

## Rules carried forward from ADR-0004

ADR-0004 also recorded rules that do not depend on the console. Superseding
it does not drop them. This ADR owns them until an owner doc restates them.

- `/v1/answer`, `/v1/chat` and `/v1/chat/completions` share one answer core
  and dispatch only to the designated reasoning model (owner:
  `docs/agent.md`; root rule in AGENTS.md).
- The agent pod is stateless: no database, no persistent volume, no sticky
  sessions. The feedback service (ADR-0005) and Open WebUI (ADR-0007) keep
  their own stores in their own pods.
- No Node.js runtime or bundler in production images, and no Streamlit or
  other secondary UI process beside the agent.
- No remote assets: nothing this repository serves loads a CDN, font or
  script from outside the cluster.
- The agent implements no login of its own. Its port 8080 stays
  unauthenticated, ClusterIP-only and limited by the agent NetworkPolicy;
  Open WebUI authenticates users through OIDC (ADR-0007 R3).

What lapses with the console: the `/ui` mounting and `UI_ENABLED` rules, the
no-JavaScript path, the `localStorage` session schema, the oauth-proxy
sidecar and Route rules, the vendored htmx and font rules and the console
CSP.

## Site impact and upgrade

The repository does not record whether a site runs with `AGENT_ROUTE=true`.
The upgrade is therefore designed to be safe in both states, and confirming
the site state is a release gate for the Route removal (D2).

| Object or input | Owner | On upgrade |
| --- | --- | --- |
| Route `rag-agent` | chart | `deploy.sh` deletes an owned Route before the first release mutation; a failed deletion blocks the release. This is today's Route-off behaviour (covered in `tests/test_airgap_deploy_sh.py`), made unconditional. A Route with foreign ownership is refused, not deleted |
| ServiceAccount `rag-agent`, the sidecar, Service port 8443, NetworkPolicy 8443 rules | chart | No longer rendered; the release upgrade removes them |
| Secret `rag-agent-tls` | service CA, from the chart's annotation | Outlives the annotation. `deploy.sh` deletes it after the release once the Service no longer requests it, and fails if it cannot. To be proven on a cluster with a service CA before the Route change is declared ready |
| Secret `rag-agent-oauth-cookie` | operator | Not chart-owned, so deploy never deletes it (D3). The first deploy does not refuse on it; after a successful rollout it prints the exact delete command. The next validate or deploy refuses while it exists, with a fixed message that names the command. No Secret value is read or printed |
| Rollback to the previous bundle | operator | A previous release with `AGENT_ROUTE=true` needs the cookie Secret (its preflight refuses without it) and gets `rag-agent-tls` back from the service CA once its Service annotation returns. Deleting the cookie Secret is therefore safe only once the new release is accepted; the printed command says so |
| `AGENT_ROUTE`, `UI_ENABLED` in `airgap.env` | operator | Become retired keys: any non-empty value is refused before mutation, and before anything is removed, with a fixed migration message through the existing retired-key check. The `AGENT_ROUTE` message says to remove the key, that the deploy then removes the agent Route, and how to check for one. The example file sets `AGENT_ROUTE=false` today (`UI_ENABLED` is only commented), so every site edits its file once |
| `oauth-proxy-image.tar`, the registry copy | bundle, operator | No longer packed or loaded. The registry copy is the site's to prune |
| `/ui` URLs and bookmarks | users | Answer the standard 404 envelope |

Nothing in this table leaves a public path: the Route is gone before the
release changes, and any other Route to the agent or Qdrant is still refused.
Release notes and the upgrade runbook state the operator actions (check for
an agent Route with `oc get route`, remove the keys, and delete the cookie
Secret once the new release is accepted) before the first release without the
console. Removal steps 3 to 5 below ship in the same release (D6), so a site
is refused for both keys once, not in two successive upgrades.

This contract lives in `validate.sh` and `deploy.sh`. If
[ADR-0016](0016-argo-cd-pinned-to-signed-release.md) (proposed) is accepted,
its sync runs with prune off and removes nothing a release drops. The Route
deletion and the retired-key refusal then belong to its bastion pre-sync
step, and the dropped ServiceAccount, the `rag-agent-tls` Secret and the
cookie-Secret command to its post-sync listing. Its ignore rule for the `rag-agent` Route host is retired with the
Route.

## High availability

ADR-0007 and ADR-0008 named the console the HA path for the front end. After
this ADR **there is no UI fallback.**

- Open WebUI stays one replica on SQLite (ADR-0008 item 7). While it is down,
  users have no chat UI.
- The agent stays multi-replica. During an Open WebUI outage operators can
  still reach `/v1/chat` and `/v1/search` in-cluster or by port-forward. That
  is an operator tool, not a user front end.
- `openwebui.enabled=false` remains the one-flag rollback (K1). It now yields
  an API-only deployment, not a console deployment.
- Front-end HA is the Open WebUI HA ADR that ADR-0008 item 7 already
  requires. This ADR does not bring it forward.

## Amendments

Each amended record carries a dated note that points here. The notes say
what changes when the removal steps ship; until then the amended text still
describes the tree.

- **ADR-0004:** status becomes "superseded by ADR-0018". "Rules carried
  forward from ADR-0004" above lists what stays in force and what lapses.
- **ADR-0008:** item 5 and the sentences "The fallback is the console or
  `openwebui.enabled=false`" and "a single point of failure with the console
  as the HA path" are replaced by the "High availability" section above.
- **ADR-0007:** the same fallback and HA wording, and K1's "the agent and the
  console are untouched", read "the agent is untouched".
- **ADR-0010:** "the console stays the docs HA path" no longer holds; there
  is no docs HA path.
- **ADR-0005:** the two console rating routes are retired; `/v1/feedback` is
  the only rating route; `console` stays a historical stored endpoint value.
- **ADR-0003:** the list of routes that write answer records and forward
  ratings drops the console.
- **ADR-0012:** D3(c), E3, G2 and decided point 6 drop the
  `AGENT_ROUTE=true` refusal and name the Route exposure check (decision 4
  above).
- **ADR-0013:** D5's "`/v1/answer` and the console" reads "`/v1/answer`". Its
  evidence table quotes the old root rule and stays as a dated record.

## Root-rule change (AGENTS.md)

Two hard-boundary sentences name the console. Neither change weakens a
boundary and neither adds words (11 words stay 11; 6 stay 6, with one path
segment fewer).

- "The optional console Route requires OAuth and its documented pin/Secret
  checks." becomes "No Route reaches the agent; Open WebUI's keeps its
  pin/Secret checks." It lands with the Route removal.
- "answers/chat/console use the designated reasoning model" becomes
  "answers/chat use the designated reasoning model". It lands with the
  console removal.

## Removal order

One concern each; tests leave with the code they test.

1. **Rating contract moves out of the console module.** No wire change.
2. **Probes stop using `/ui`.** Acceptance, live checks, application
   contracts, local smoke and the live-stack text use `/healthz` and
   `/v1/chat`.
3. **Agent Route and OAuth sidecar.** Chart objects and values, the
   `AGENT_ROUTE` key, pack, load, validate and deploy branches, the image pin
   and its licence row, the Kind values stub, the upgrade cleanup and
   refusals above, the exposure-check exemption, both z/OS refusals, the
   Route runbook and release notes, the first AGENTS.md sentence.
4. **Console application.** The `webui` package and its mount,
   `Settings.ui_enabled`, the `UI_ENABLED` key and `ui.enabled`, the console
   metric label, the console and browser tests, the browser workflow, the
   demo recorder, the vendored htmx and Plex licence rows, the `browser`
   marker and the mypy entry, the allowlist and review-tooling path rules,
   the console contract and context-map link in the owner docs, the second
   AGENTS.md sentence.
5. **Dependencies.** `jinja2`, `python-multipart`, `markupsafe`, the three
   lock artefacts, wheelhouse, licence inventory.

The amendment notes above landed with this record. Taskfile edits in
steps 2 to 4 are proposed to the Verifier, not made by the removal PRs.

## Considered options

- **Keep the console frozen.** It keeps a fallback nobody uses and keeps
  every cost in "Context". Rejected by the maintainer's direction.
- **Remove the Route, keep `/ui` in-cluster.** It keeps the code, the tests
  and the browser lane for a path reachable only by port-forward.
- **Keep the OAuth Route as an authenticated API entry.** The sidecar
  authenticates browser sessions, not API clients, and ADR-0012 already
  refuses it for reads. No consumer is known.
- **One removal PR.** It mixes a wire-neutral refactor, a site upgrade
  contract and a dependency change, and cannot be reviewed or reverted in
  parts.

## Consequences

- One front end, one external Route, one browser-facing contract to verify.
- No browser lane; console behaviours such as the no-JavaScript path and the
  strict console CSP are no longer product behaviours.
- An Open WebUI outage is a UI outage until its own HA decision.
- Every site edits its keys once and deletes one Secret after accepting the
  release, because removal
  steps 3 to 5 ship in one release (D6). A site that skips the step is
  refused before any change.
- Verification of the removal steps follows the packaging/deploy,
  HTTP/lifecycle and release rows of
  [live-stack](../live-stack.md#verification-minimums).
