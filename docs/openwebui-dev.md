# Open WebUI dev environment and acceptance lane

Owner of the supported way to run the main docs platform (Open WebUI over the
agent, ADR-0007) on Kind, and of the
suite that proves its conditions by execution. The chart (`charts/mainframe-rag`,
Open WebUI templates) owns what is deployed, the [Rosetta Pipe](../charts/mainframe-rag/files/openwebui/docs_pipe.py)
owns the answer path, [deploy.md](deploy.md) owns the site procedure. This file
owns only the Kind tooling around them. Scripts: `scripts/openwebui/`.
Design records (dated, unchanged): [kind trial](records/2026-10-24-openwebui-kind-trial.md),
[hands-on setup](records/2026-10-24-openwebui-hands-on.md).

Both entry points render the chart and the Pipe from the **working tree**, never
from a git ref: `helm template` runs on a copy of `charts/mainframe-rag`, whose
`files/openwebui/docs_pipe.py` is the Pipe's only copy
(its sha256 is checked against the rendered ConfigMap). The values file
(`scripts/openwebui/values.yaml`) supplies every site input the chart needs
(Secret name, host, OIDC provider and roles, IdP egress CIDR, Route destination
CA), so the render still works once the chart fails closed without them. Kind
stand-ins: `kind-support.yaml` (test IdP Dex, router stand-in, kubelet-probe
policy), restricted-v2's UID patch, `dev-app.yaml` (dev only: namespace and
agent relay). Production has none of them.

<a id="dev-environment"></a>
## Dev environment

`sh scripts/openwebui/dev.sh [--dry-run] up|ready|status|urls|down|agent-down`
(also `images|agent-up|cluster|deploy|relay|provision|smoke`; Task:
`local:openwebui:dev-up|dev-dry-run|dev-down|acceptance`). A long-lived Kind
cluster (`owui-hands-on`), the chart's Open WebUI objects, a test IdP with three
users, and the local agent lane (vLLM models, dedicated Qdrant, `local:stack`)
behind a host relay, reachable from the Windows browser at `https://owui.localhost/`.
`--dry-run` validates tools, pins, the chart render, both manifest sets, ports,
memory and the lock without docker or a cluster. Run it with an isolated
`OWUI_STATE`.

| Guarantee | Mechanism |
|---|---|
| RAM admission | `up` sums the whole plan (both models, stack, node cap, headroom) against MemAvailable and exits 75 before starting anything; the heavy lock held exits 75 with a message |
| Only its own cluster | `down` deletes `KIND_NAME` only when `cluster.created` records the node container id; a kind or docker failure keeps the record and retries |
| Private state | `$OWUI_STATE` (default `~/.local/share/mainframe-rag/openwebui-dev`; the old `openwebui-trial` directory is reused while it is the only one) is mode 700; passwords, keys and the kubeconfig mode 600 |
| Secrets | files and stdin only, never argv, never logs; output carries ids, counts, states |
| Local CA | name-constrained to `localhost`, `.localhost`, `.svc`, `.svc.cluster.local`, so importing it into a browser store cannot vouch for other sites; an older unconstrained CA is replaced on `deploy` |

The agent lane runs from this working tree (`AGENT_SRC`); after any rule-module
change run `INGEST=always dev.sh up` (a rule-module change forces a re-embed).
The IdP CA reaches the pod only through the chart input `openwebui.oidc.caBundle` (`--set-file` of the run's CA), so the dev environment and the lane also exercise that input against a private-CA IdP. Pins for the dev-only images live in `scripts/openwebui/pins.txt`; the proxy
image digest comes from `images.txt`.

<a id="acceptance-lane"></a>
## Acceptance lane

`e2e.yml` job `kind-live-rehearsal`, lane `openwebui` (`workflow_dispatch` and
nightly on main, like every Kind lane; never on `pull_request`). It runs the
lane's normal pipeline first, so the agent is the one the other Kind lanes
deploy from the bundle: test gateway with mock reasoning and embedding models,
the synthetic corpus, no GPU, no hash mode. Before the egress boundary closes it
pulls the derived Open WebUI image **by the digest `images.txt` pins** (the `qdrant-pdf-rag-openwebui` row; the lane fails closed while it says `sha256:PENDING`, and `pins.txt` holds no copy), plus the pinned Dex and nginx images, and loads all three into the node (`acceptance.sh images`; `OWUI_BUILD=1` builds from `images/openwebui/Containerfile` instead, dev only). Behind the
boundary it deploys the chart objects and stand-ins into the lane's namespace
(`acceptance.sh deploy`) and runs `acceptance.py` through port-forwards
(`acceptance.sh run`). The JSON result is kept as lane evidence
(`diagnostics/openwebui/acceptance.json`, ids and states only).

`scripts/openwebui/acceptance.py` collects (kubectl, HTTP as the signed-in
users through the router stand-in); `scripts/openwebui/checks.py` judges.
Every rule in `checks.py` has a counterexample in
[tests/test_openwebui_acceptance.py](../tests/test_openwebui_acceptance.py).

| Check | Executed as |
|---|---|
| arbitrary non-root UID | `id` in the container equals the namespace UID, group 0, not the image `USER`; every container has the restricted shape |
| zero egress | the pod's CoreDNS queries name only the IdP and the agent; real sockets from the pod reach the agent and the IdP and fail to reach 1.1.1.1, 8.8.8.8, the API server, Qdrant, the gateway and a pod in another namespace; the lane's shared boundary policy excludes the Open WebUI pod, and the suite fails if any policy but the chart's selects it for egress |
| no vector store or uploads after use | `inspect_data.py` in the pod after answers: no vector paths or tables, no `uploads/`, no retrieval rows |
| Rosetta models only | both users list exactly the docs Pipe's entries `mainframe_rag_docs.standard`, `.quick`, `.thorough`; IdP group claim mapped; signup and password login refused |
| citations | one saved turn has finished, text, and source events with documents (the Pipe's source chips) |
| legacy chat | a chat stored with the pre-manifold model id `mainframe_rag_docs` is no longer listed, `/api/config` serves `default_models` = `mainframe_rag_docs.standard`, and a turn on that chat sent with the default answers with source chips. The browser's own switch to the default (`Chat.svelte` `loadChat`) is the pilot browser trace |
| C1 admin edits | a live admin config edit takes effect, never reaches the `config` table and is gone after a restart |
| restart persistence (RWO) | chats, the Rosetta Function bytes (sha256 equal to the repository Pipe) and the grant survive a Recreate rollout; the next chat answers |
| retention purge (S2) | an aged chat and an orphan upload are removed by the chart's own `purge_chats.py`, the canary is gone from every file on the claim, a fresh chat survives, and the next ordinary chat answers |
| log canary (S4) | no question canary, password or key occurs in the Open WebUI, agent, router or Dex logs |
| blocked paths | the allow-list paths answer the proxy's 403 `denied`; an allowed path still answers 200 |
| API alongside | inside the agent pod, `/healthz` answers 200 and a direct `/v1/chat` turn finishes `stop` with content and non-inferred citations, before and after the Open WebUI restart |

<a id="team-tools-lane"></a>
**Team tools** (ADR-0010 T4, same lane, after the checks above:
`acceptance.sh team-tools`, `acceptance.py team-tools`). The fake Splunk MCP Server the gateway's
unit tests use (`tests/fake_splunk_mcp.py`) runs in a pod on the lane's agent image, served over
HTTPS with the run's CA (`scripts/ci/fake_splunk_mcp_server.py`, `kind-splunk.yaml`; synthetic
templates, indexes and rows). Open WebUI is re-rendered from the chart with `teamTools` on in
bearer mode: the shipped example configuration pointed at the fake, the team group's id read from
Open WebUI, the lane's admin role approved for the gateway (`teamTools.splunk.approvedRoles`), the IdP CA inside the complete bundle (`gateway.caConfigMapName`, no
`openwebui.oidc.caBundle`), and a shared `gateway.apiKeySecretKey` (`api-key`, not a LiteLLM key)
beside Open WebUI's own `openwebui-llm-api-key`. The lane's default-deny egress policy excludes the
gateway pod as it excludes Open WebUI. Step 9's admin step is done through the admin API here.
These checks run in this lane only, never at a site; a site admin reads the same `/api/models`
listing by hand ([step 9](deploy.md#gitlab-gateway-deploy)). The two Team-model checks are shown
failing by `tests/test_openwebui_acceptance.py`, not in the lane, which stores a correct row.

| Check | Executed as |
|---|---|
| gateway start | the gateway's `splunk_gateway_start` line says `ok`, `bearer`, two templates, and the pod is Ready |
| sign-in again | both users sign in after the re-render (the IdP CA only inside the complete bundle) |
| admin-only, then the row | the connection model `team.mock-reasoning` is listed for the admin, not the team user; the override row stores the tool, `function_calling: native`, `capabilities.builtin_tools: false`, no base model and one read grant for the team group |
| T4 models and tools | the team user lists the Docs models and the Team model with `server:mcp:splunk`; the docs user lists the Docs models only; no Docs model has a tool; `/api/v1/tools/` lists the tool server for the team user only |
| one Team model per tool set | in the admin's `/api/models`, which lists every model, the Team model is there and no model carries more than one tool server (`team-model-one-tool-set`; ADR-0010 TD1, ADR-0011 D4). It reads the stored row, the tools a chat starts with. The lane runs one gateway, so one Team model; the two connection entries of a render with both gateways are pinned by the chart tests and not run here |
| built-in tools off | in the same listing the Team model has `info.meta.capabilities.builtin_tools: false` (`team-model-builtin-tools-off`; an absent key is on, Open WebUI's default). It reads the applied row: the lane's Team chat sends no session id, so no lane turn is a browser turn and none shows which tools such a turn carries |
| MCP handshake | `/api/v1/tools/id/server:mcp:splunk/specs` from inside the pod (Open WebUI's own `connect_mcp_server`): the two templates for the team user, 404 for the docs user |
| tool call | Open WebUI's `MCPClient` in its container, url and expanded key from its own `TOOL_SERVER_CONNECTIONS`: rows, framed as untrusted, redacted |
| Team model chat | the team user's completion answers (the own key, the CA bundle and the model egress rule reach LiteLLM; with `model_ids` set, the listing above never asks LiteLLM); the docs user's is refused (v0.13.4: 400 "Model not found") |
| closed surfaces | the proxy's own 403 for the tool-server, connection and task APIs and the tool routes beyond the listing; only the repository's Functions; a user cannot create a model |
| network | a pod outside Open WebUI cannot reach the gateway (pod IP and Service) but reaches LiteLLM (control); Open WebUI reaches the gateway and LiteLLM, not Splunk; the gateway reaches Splunk, not LiteLLM, the agent or the API server (a public address is the runner gate's) |
| log canary | no MCP token, bearer secret or own key value in the gateway, fake Splunk or Open WebUI logs |

<a id="zos-read-lane"></a>
**z/OS dataset reads** (ADR-0012, same lane, after team tools:
`acceptance.sh zos-read`, `acceptance.py zos-read`). The chart's bridge is rendered from the
working tree with `zosRead` on (plain FTP accepted, a documentation-range z/OS address). The lane
patches the deployed Deployment into `--mock` mode with the synthetic fixtures in
`kind-zos.yaml`, keeping its label, so the chart's own Service and NetworkPolicy are what the
lane proves; the chart never renders mock mode. The agent gets its `ZOWE_MCP_*` entries exactly as
rendered. A client pod calls the agent's `/v1/chat` in the Pipe's request shape, holding the
Pipe's read secret from the lane's `rag-zos-pipe` Secret as a mounted file (ADR-0012
D3(e); never in argv or output), so the docs Pipe itself and its audit tag are not exercised
here. The lane's default-deny egress policy
excludes the bridge pod. Limit: the bridge's two "blocked" egress probes (to the agent and the
API server) use Service names, count a name-resolution failure as blocked, and have no positive
control from the bridge, so on their own they do not prove the bridge's egress rule (open follow-up:
probe by IP with a DNS control). The chart refuses reads while its docs Pipe lacks the audit
tag. Checks: an allowlisted read (outcome `complete`, byte count equal to the
fixture), an off-list read (`denied`, no fixture text), the next ordinary request (a cited answer
with no z/OS fields), the allowlisted read without the Pipe secret and with a wrong one (answered
as with reads off: no z/OS fields, no fixture text, no audit line), the bridge's 401 without the bearer or with a wrong one, and both
NetworkPolicy directions.

Not automated (site checks, [deploy.md step 9](deploy.md#splunk-gateway-deploy)): the admin UI
path of the admin step, a tool call the model itself makes in a chat (the stand-in model emits
no tool calls), whether the chat preselects the tool, and oidc mode.

<a id="operator-lane"></a>
**Operator-deploy lane** (`openwebui-operator`, same job and triggers). The lane above
adds the chart's Open WebUI objects itself (`helm template --show-only` plus `kubectl apply`).
This one runs the site's own commands on the bootstrapped bundle, with Open WebUI on and the
`OPENWEBUI_*` keys in `airgap.env` (`acceptance.sh operator site-env`); the Open WebUI and
proxy images come from the bundle through `airgap:load`. It follows the
[site procedure](deploy.md#docs-front-end):
- **Platform stand-ins** (`acceptance.sh operator prepare`, `scripts/openwebui/kind-platform.yaml`):
  the `route.openshift.io/v1` Route CRD, the namespace service CA (`openshift-service-ca.crt`),
  the serving-certificate Secret `rag-openwebui-tls` signed by that CA, and restricted-v2's UID
  assignment as a MutatingAdmissionPolicy on the Open WebUI pod (the lane's Kind cluster enables
  the alpha API). Then the test IdP and the operator Secret (step 2). These are rehearsal
  infrastructure; no product manifest or script has a Kind path.
- **First pass:** `sh scripts/tools/run-task.sh airgap:pipeline` (step 3). Deploy must verify the
  Route and print `docs Pipe NOT installed`.
- **Second pass** (`acceptance.sh operator admin`, step 4): the router stand-in is configured from
  the stored Route (host, destination CA, timeout). The lane proves that no Function exists yet
  (`pipe-absent-before-key`). It signs in as the IdP admin, adds the API key to the Secret as
  `admin-api-key`, and re-runs `airgap:deploy`. The installer then adds the Pipe.
- **Checks** (`acceptance.sh operator run`, step 5): groups and the model grant, then the same
  checks as the lane above, run against the objects the operator deploy created.
- **Rollback K1:** `operator record` stores the chats and the claim uid. `OPENWEBUI_ENABLED=false`
  plus `airgap:deploy` is followed by `operator off`: no Open WebUI object or pod remains, the
  claim is the same object, and the agent API answers (the API-alongside check). Then `OPENWEBUI_ENABLED=true` plus
  `airgap:deploy` (the Pipe is reinstalled from the kept key) is followed by `operator on`: the
  same claim, every recorded chat, the grant, the repository Pipe, and an answered next chat.
- **Copy-out and restore** (after K1): `operator record`, then `operator copy-out` runs
  the [copy-out block](deploy.md#owui-copy-out) of the workspace's `deploy.md` as written
  (kubectl for `oc`, a private directory under `OWUI_STATE` for A's workspace). The tar's
  `webui.db` must match the pod's sha256, the copy is mode 0600, and no Open WebUI or helper
  pod is left. `airgap:deploy` stands in for B's deploy (the same release, so no migration);
  `operator copy-later` writes an answered chat the copy lacks. `operator restore` runs the
  [restore block](deploy.md#owui-restore) and requires the restored `webui.db` sha256 to equal
  the copy's. After A's `airgap:deploy`, `operator restored` proves what `on` proves, and
  that the copy-later chat is gone. The restricted-v2 UID stand-in also assigns the helper pod
  (`rag-openwebui-copy`) its UID, as the SCC does on OpenShift.
- <a id="slow-model"></a>**Slow model** (`acceptance.sh operator paced`, CI stand-ins only;
  it runs between `run` and `record`; its [tool-research turns](#slow-model-tools) run last
  in the lane): the mock model paces only a question that carries the
  lane's marker (`MOCK_PACED_*` in `scripts/mock_vllm.py`, set on the lane's mock Deployment). It
  sends its headers, stays silent 150 s, as a reasoning model does while it thinks, then streams
  for 90 s. One such question goes down three paths at once, each through the router stand-in,
  the allow-list proxy, Open WebUI, the Pipe, the agent and the gateway:
  - the browser's path (a socket session): Open WebUI answers at once and saves the message from
    a background task;
  - the API path for a saved chat: one request stays silent until the answer is complete
    (v0.13.4 replies with JSON at the end);
  - the OpenAI-compatible stream: no saved chat, SSE.

  Each must finish with its citation (source chips; on the stream, a line under the Pipe's
  Citations header plus finish `stop` and `[DONE]`). The client's timings must show that the
  silence and the stream really happened. `paced-stand-in` checks that the settings exceed twice
  the largest default idle limit (60 s) and stay 20 s inside the agent's deadline. The limits on
  the path, as measured:

  | Hop | Limit | Where |
  |---|---|---|
  | Router (Route) | 300 s idle (HAProxy `timeout`; the stand-in nginx reads it from the stored Route); a site sets it with `ROUTE_TIMEOUT_S` | `templates/openwebui-route.yaml:14`, `values.yaml` `route.timeoutSeconds` |
  | Allow-list proxy | 600 s read and send idle, or the Route's timeout when that is longer | `files/openwebui/proxy.nginx.conf:116-117,140-141`, `templates/_helpers.tpl` `openwebuiProxyConf` |
  | Open WebUI v0.13.4 | none on a Function's stream; `AIOHTTP_CLIENT_TIMEOUT` serves the disabled OpenAI/Ollama connections; the socket pings every 25 s | image `open_webui/env.py:509-513,598-602` |
  | docs Pipe to agent | 300 s per read (`TIMEOUT_S`), 10 s connect. With `ROUTE_TIMEOUT_S` and `REQUEST_DEADLINE_S` raised above 300 s, a model silent for 300 s after the first answer token races this read against the agent's own 300 s model wait (`answer_timeout_s`); the user sees one of two outcomes. The agent's wait ends first: the partial answer stays, followed by "The reasoning model did not respond in time. Retry in a moment." and the status "Incomplete generation — output was cut off". The Pipe's read ends first: the partial answer is dropped, replaced by "The documentation service could not be reached. Retry; if it persists, contact the operators." and the status "Request failed". Under a deadline below 300 s the deadline's frame comes first | `files/openwebui/docs_pipe.py:826-829,944` |
  | Agent request | 270 s total (`REQUEST_DEADLINE_S`): the binding limit; past it the stream ends with a fixed error frame | `values.yaml` `requestDeadlineSeconds`, `agent/app.py:494,514` |
  | Agent to gateway | 300 s per read (`answer_timeout_s`) | `config.py:236`, `agent/answer.py:1812` |
  | Gateway (pinned LiteLLM) | 6000 s (`REQUEST_TIMEOUT` default); the site's gateway is the platform's | image `litellm/constants.py:444,452` |

  On a `/v1/chat*` stream the agent's headers leave before its first retrieval, and until the
  first answer token it writes a `: keepalive` comment after every 15 s without a frame
  ([stream first](agent.md#3-streaming-sse)), so the Pipe's read is never silent for the model's
  first-token wait. The Pipe passes no comment on: every hop above it still sees that whole
  silence (the API path for a saved chat sees the whole answer), and these three paths keep
  asserting it. Real
  models' timing is measured in the [release gate](release-verification.md#openwebui-pass), not here.
- <a id="slow-model-tools"></a>**Slow model, stream first and tool research** (`acceptance.sh
  operator tools-prepare`, `tools-env`, `paced-tools`; CI stand-ins only; the lane's last step,
  so every step above keeps the deployment it had). Tool research is switched on as
  [deploy.md](deploy.md#owui-tool-research) tells a site:
  - `tools-prepare` creates the operator Secrets the z/OS read keys and
    `TOOL_RESEARCH_PIPE_SECRET` name (`rag-tools-pipe` holds tool research's own secret, a
    generated value of its own, never the read's) and applies the lane's
    stand-ins (`kind-zos.yaml`: the fixture members, the kubelet-probe policy the bridge needs to
    turn Ready on Kind, and the client pod that holds the Pipe's two secrets as Open WebUI does);
  - `tools-env` prints the `airgap.env` lines: z/OS reads against those stand-ins, research mode,
    `TOOL_RESEARCH_TOOLS=dataset_read,manuals_search` and `TOOL_RESEARCH_PIPE_SECRET`, at the
    chart's request deadline;
  - the operator's own `airgap:validate` (its summary must state the tools) and `airgap:deploy`
    deploy the bridge and set both switches;
  - `paced-tools` puts the deployed bridge in mock mode (lane-only, as the
    [z/OS read phase](#zos-read-lane) does), restarts the agent once the bridge is Ready (deploy.md's
    remedy when a replica read the bridge's tool list too early), grants the entry to the docs
    groups, and runs the phase.

  The phase first holds deploy.md's checks (`tool-research-on`: the switch on both sides, every
  agent replica's `tool_research_catalogue` line offering both tools, the entry listed for the
  docs user). Then four marked turns run at once, so the phase takes one answer's time: a
  tool-research turn through Open WebUI as a user of the entry, and a tool-research, an ordinary
  and a research-mode turn straight to the agent from the client pod (`stream_probe.py`, the
  Pipe's request and, for tool research, its two headers: the audit tag and tool research's own
  secret from the `rag-tools-pipe` mount, in the read secret's header, ADR-0017 D4). The tool-research question names the
  fixture member, so the turn reads it through the bridge; the stand-in's planner then asks for
  one manuals search. A search that added excerpts is followed by the planning call that ends
  the stage; one that found nothing new ends the stage itself. The lane's corpus decides
  which, the turn's final frame states it (`model_done` or `no_new_hits`), and the steps
  expected of the turn follow it. Per direct turn:
  - `paced-<turn>-start`: status 200 and headers within 2 s of the request;
  - `paced-<turn>-silence`: no gap between two writes longer than 20 s (the 15 s keepalive
    interval plus 5 s) from the headers to the first model token, timed on the client's side of
    the socket; at least nine comments in the 150 s wait, none after the first model token, and
    a first token that waited the 150 s. The agent's ledger is text but not a model token;
  - `paced-<turn>-steps`: a `started` and a `done` frame for each step in order (search, read,
    planning, search, and the second planning call when the search added excerpts), then
    `answering started`; the first with the headers, all
    before the first model token, a planning call's two frames at least its planning time apart,
    and no frame outside the closed vocabulary. An ordinary or research-mode turn states steps
    only by the agent's switch, so no frame is also right there;
  - `paced-<turn>-answer`: text spread over the 90 s stream, the cited list, the final frame with
    `stop`, then `[DONE]` and nothing after; `paced-agent-tool-calls`: one complete read and one
    search, the stage ended by the planner (or by a search with nothing new), never by a
    timeout or a limit.

  Through Open WebUI (`paced-owui-tool-steps`): Open WebUI answers the request within 2 s, the
  saved message shows the Pipe's status for each of those steps in order (either of the two
  sequences above, never a mix), all on show long before the first model token, then one
  closing status, and the whole cited answer after the paced time. Then the negative, both ways: the
  same question with the lane's second marker makes the planner write a query the stand-in
  embedder refuses (503), so the model-written search fails after the response started.
  `paced-agent-tool-failed`: the steps up to that search, one error frame with the fixed
  `upstream_error` / `retrieval failed`, then `[DONE]`. `paced-owui-tool-failed`: the Pipe's
  fixed text as the whole message and `Request failed` as the closing status. `paced-tool-audit`:
  the agent's audit lines show each tool turn's search once, so nothing was sent twice. A read
  that fails at the bridge is not this negative: the agent states it in the ledger and still
  answers ([contract](agent.md#tool-directed-research)).

  **Planning pacing.** A marked turn's planning call is answered after `MOCK_PACED_PLAN_MS`
  (2 s) with a strict planning reply, not paced like the answer: at the answer's 240 s it would
  end the 20 s stage by its timeout before any step, and the turn would prove nothing about
  steps. At most two planning calls of 2 s keep the stage near 5 s of its 20 s budget and inside the
  37 s the chart's 270 s deadline leaves before the answer's reserved time, long enough to
  tell a step's `started` frame from its `done` frame, and leave the 240 s answer 20 s of
  margin under the deadline (`paced-planner`). The timeline of each turn (seconds to the
  headers, longest gap, first token, end) is in `paced-tools.json`, with no question, answer,
  status text, secret or address.
Evidence: `diagnostics/openwebui/` (`checks.json`, `first-pass.json`, `paced.json`,
`paced-tools.json`, `rollback-*.json`, and the operator's deploy logs).

Not proven here: the real IdP, router, service CA operator and SCC (stand-ins, see the hands-on
record), model quality and real model timing (mock models), the browser's socket transport
(the checks read the saved message), the node-level pre-NAT flow audit of the
2026-10-24 trial (the DNS and socket checks replace it in CI), and anything
about the site's CNI beyond Kind's NetworkPolicy engine. A failed lane is a
product defect or a lane defect; do not weaken a rule in `checks.py` to pass.

The same workflow's `image-openwebui` job (dispatch and nightly only) builds
that Containerfile and pushes `ghcr.io/<owner>/qdrant-pdf-rag-openwebui` with the commit-SHA tag,
sets the `v0.13.4-slim` tag only if it does not exist yet (never moves it), and
writes the manifest digest, the tag outcome and a rebuild-reproducibility probe to the job summary; the `images.txt` pin is a separate PR. Every other e2e job that runs
the operator flow sets `OPENWEBUI_ENABLED=false` (the front end is default-on
and fails closed without site inputs); only the `openwebui` and `openwebui-operator` lanes deploy it.

<a id="gate-map"></a>
### ADR-0007 gate to evidence map

A green lane is not "all gates passed". Each condition and where it is proven:

| Gate | Proven by |
|---|---|
| C1 admin edits revert on restart | lane `admin-edit-reverts` (`scripts/openwebui/checks.py`) |
| V1 no second vector store | lane `data-dir`, `docs-model-only` (no upload/knowledge path: `blocked-paths`); chart env pins in `tests/test_helm_chart_contracts.py`; memory/notes refusal: site acceptance only |
| V2 answers only through the agent | `tests/test_openwebui_docs_pipe.py` (`test_pipe_never_declares_token_or_request_parameters`, `test_task_calls_never_reach_the_agent`); lane `docs-model-only` and installer refusal of other Functions (`tests/test_openwebui_frontend_scripts.py`); "agent requests equal user turns": site acceptance only |
| V3 contract fidelity | `tests/test_openwebui_docs_pipe.py` (error-code table, stream, citations); lane `answer-citations` |
| R1 non-root, restricted | lane `uid`, `pod-security`; pinned digests: `tests/test_helm_chart_contracts.py`, `images.txt` |
| R2 offline, zero egress | lane `dns-egress`, `egress-probes`, `egress-policy-owner`; policy render: `tests/test_helm_chart_contracts.py`; browser external fetch: site acceptance only |
| R3 identity | lane `group-claim`, `role-revocation` (a Dex user in neither role list gets no session), `sso-only`, private-CA IdP sign-in (`openwebui.oidc.caBundle`; a corrupt bundle is refused at render and by the ca_trust init step: `tests/test_helm_chart_contracts.py`); session expiry and Route-only ingress: `tests/test_helm_chart_contracts.py`, site acceptance |
| E1 allow-list proxy | lane `blocked-paths` (403 from the sidecar; NUL path asked on the sidecar itself); `tests/test_openwebui_proxy_nginx.py` (CI `sim` lane, prepared image) runs the real image against every variant |
| S1 RWO block PVC, one replica | lane `restart-persistence`; `tests/test_helm_chart_contracts.py` (claim), `tests/test_airgap_validate_sh.py` (NFS refused); block semantics: site acceptance only |
| S2 30-day purge | lane `retention-purge` (chart's `purge_chats.py`, next chat); `tests/test_openwebui_frontend_scripts.py` |
| S3 backups and admin access | site acceptance only (backup window, storage-class encryption) |
| S4 no content in logs | lane `log-canary` |
| L1 licence | `tests/test_license_inventory.py`, `docs/licensing.md`; branding unmodified: derived layer changes ownership only (`images/openwebui/Containerfile`) |
| P1 patch policy | process (pin-bump PR re-runs this lane on the new digest) |
| K1 rollback by one flag | `tests/test_helm_chart_contracts.py` (`test_openwebui_opt_out_is_byte_identical_to_a_chart_without_the_component`) |
