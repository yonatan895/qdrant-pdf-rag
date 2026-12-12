# Release notes

Owner: this file announces changes to the upstream/gap extension surface
([ADR-0009 §9](adr/0009-gap-fork.md#9-extension-surface-open-question-2-decided)).
A gap import diffs it between two releases. Append one section per change,
newest last; never rewrite a published entry.

```text
## YYYY-MM-DD GH#NNN <title>

<What changed and what the operator or gap maintainer does.>

- removed `<category>:<item>`; replaced by `<new>`; migration: <kind> in `<path>`
- removed `<category>:<item>`; retired by ADR-NNNN
```

- One `- removed` line for each item that leaves the surface, including a
  task or flag kept only as a refusing stub. Omit `; replaced by ...` only
  for a retired key that nothing replaces.
- `<category>` is a key of `tests/fixtures/extension-surface.json`, and
  `<item>` is exactly as it appears there.
- `<kind>` and `<path>` name the migration in the category's owner file:
  - `retired-key` in `scripts/airgap/model_config.py`: a `RETIRED_KEYS`
    entry whose message names the new key;
  - `refusal` in the taskfile or script: the stub that refuses the old task
    or flag with a fixed message naming the new one;
  - `refusal` in another owner: a fixed refusal line naming both names
    (see ADR-0009 §9).
- `retired by ADR-NNNN` removes an item with no successor; the ADR must be
  accepted and name the item (a dotted parent names a chart value). A retired task needs nothing else. Any other retired item is an
  input, so its owner keeps an executable fixed refusal naming it, and a test
  names it (ADR-0009 §9).
- `tests/test_extension_surface.py` checks every line against the code. An
  added item needs no entry.

## Entries

## 2026-10-30 GH#1118 Deploy refuses an unverified checkout

Outside dry-run, `airgap:load`, `airgap:deploy`, `airgap:ingest` and
`airgap:validate` (and so `airgap:pipeline`) now run only from a verified
signed release: the checkout `bootstrap.sh` made from the signed bundle, with
`SNEAKERNET_TRUSTED_PUB` set to the release signing public key obtained out of
band. A plain clone, a missing anchor, a signature the anchor does not verify,
HEAD other than the MANIFEST sha, or a tracked or hidden change is refused
with a fixed message. Dry-run is unchanged. Operators export
`SNEAKERNET_TRUSTED_PUB` for every stage, not only `bootstrap.sh`. Connected
developers and the connected CI and Kind lanes that run these stages from a
plain checkout set `AIRGAP_UNVERIFIED_CHECKOUT=1` together with
`CI_REHEARSAL=1` in the process environment (never in `airgap.env`, never in
the air gap). See [deploy §4](deploy.md#4-signing-and-provenance).

## 2026-10-31 GH#1118 Retire-legacy refuses an unverified checkout

Outside dry-run, `airgap:retire-legacy` (`scripts/airgap/retire_legacy.sh`,
which uses the Qdrant writer key) now runs the same verified-release guard as
load, deploy, ingest and validate, before any cluster or Qdrant contact. Run
it from the checkout `bootstrap.sh` made from the signed bundle, with
`SNEAKERNET_TRUSTED_PUB` exported. The connected opt-out is unchanged:
`AIRGAP_UNVERIFIED_CHECKOUT=1` only together with `CI_REHEARSAL=1` in the
process environment, never in the air gap.

## 2026-10-31 GH#1118 GitLab CI runs on the dev kit image

The default `CI_PYTHON_IMAGE` in `.gitlab-ci.yml` is now the dev workspace
image, `$CI_APPROVED_REGISTRY/qdrant-pdf-rag-devkit` by the digest in
`scripts/tools/devkit-pin.txt` (ADR-0009 §8). Install the kit image there
(`scripts/devkit/install.sh --registry <CI_APPROVED_REGISTRY>/qdrant-pdf-rag-devkit`)
and leave the project variable `CI_PYTHON_IMAGE` unset; a Python job (lint,
test, hazards, sim, gate-l1) on any other image fails with a fixed message. Jobs use the image's installed dev
environment and its Task and Helm, so these GitLab CI/CD variables are retired:

- `CI_HELM_ARCHIVE`: the `hygiene` job refuses it with a fixed message naming
  `scripts/devkit/link-tools.sh`. Delete the project variable. To rerun a
  pipeline for a ref older than this change, pass it as a variable of that run
  only.
- `PIP_FIND_LINKS` and `PIP_INDEX_URL`: no longer read, and not refused, since
  pip itself honours them and a platform may set them for other projects. No
  GitLab job installs a package any more.

`CI_TASK_ARCHIVE` is unchanged and still required for `test`, `sim` and
`hazards`: the image holds the Task binary only, and the artifact tests and the
doctor read the archive. These variables are not items of the derived
extension surface, so this entry has no `- removed` line.

## 2026-10-31 GH#1174 Offline reference docs in the release bundle

The bundle gains the required signed member `reference-docs.tar.gz` and three
MANIFEST fields (`reference_docs`, `reference_docs_sha256`,
`reference_docs_sets`). `bootstrap.sh` verifies it and unpacks it to
`dist/reference-docs/` (start at `INDEX.md`): this repository's docs at the
release commit and 38 version-matched upstream doc sets. Nothing to do for the
gap maintainer; `dist/reference-docs/` is untracked, like the other members.

## 2026-10-31 GH#1118 Release origin and the gap trust anchor

The signed bundle MANIFEST now declares its release origin, `origin: upstream`
(`pack.sh`; a gap release will declare `origin: gap`). Outside dry-run the
live stages accept a bundle only when its signature verifies with the anchor
for that origin: `SNEAKERNET_TRUSTED_PUB` for upstream, as before, and the new
operator key `SNEAKERNET_GAP_TRUSTED_PUB` for gap releases. A MANIFEST without
an `origin:` line is refused, so roll back to a release packed before this
change with that release's own bootstrap and scripts in its own workspace.
Keep both anchors as plain files in `/work/anchors/` on the bastion, never
inside a workspace or bundle and never as links, and never point the two
variables at the same key: each is refused with a fixed message.
`bootstrap.sh` applies the same rule when an anchor is set, the release import
accepts only `origin: upstream` under the same anchor rules, and
`scripts/devkit/install.sh` refuses an upstream anchor that is the gap key
(compared as keys, so a PEM and a DER copy of one key are refused). Both anchors are listed, commented out, in
`airgap.env.example`. Nothing is removed.

## 2026-11-17 GH#1255 Open WebUI answer depth: grant each Rosetta entry

The docs Pipe is now a manifold. Open WebUI lists three models instead of one:
`mainframe_rag_docs.standard` "Rosetta" (the default and the old behaviour),
`mainframe_rag_docs.quick` "Rosetta – quick" (`low` effort) and
`mainframe_rag_docs.thorough` "Rosetta – thorough" (`xhigh` effort, which the
default `LLM_REASONING_EFFORTS` offers). The old model id `mainframe_rag_docs`
is gone, and its read grant does not carry over. The site admin does the
following ([deploy step 5](deploy.md#owui-answer-depth)):

1. Run `airgap:deploy` as usual. It installs the new Pipe; no new
   `airgap.env` key is needed.
2. Immediately after the deploy, in the Open WebUI admin UI, grant read
   access to all three entries, quick and thorough included, to the same
   users or groups that had the old Rosetta model (maintainer decision
   2026-11-16: no entry is held back until a later probe). Until then,
   ordinary users see no model.
3. As an ordinary user, open a chat started before the upgrade. It switches
   to "Rosetta"; send one question and check the citations.

API callers that used `mainframe_rag_docs` must switch to an entry id. Some
thorough answers may end at the 270 s request deadline; thorough is visible
from the upgrade on, and the site eval measures how often that happens
afterwards. Nothing is removed from the
extension surface.

## 2026-11-17 GH#1289 Answer depth follows the offered efforts: grant all three entries

The Rosetta entries no longer carry a fixed effort. The docs Pipe sends a
symbolic depth and the agent resolves it from its own `LLM_REASONING_EFFORTS`:
quick is the lowest offered effort, thorough the highest, and standard the
configured simple/complex default, as before. A site offering
`low,medium,high` answers thorough at `high`; once the platform offers `xhigh`,
thorough uses it with no repackage. The site admin does the following
([answer depth](deploy.md#owui-answer-depth)):

1. Run `airgap:deploy` as usual; the Pipe and the agent upgrade together (an
   agent older than this change refuses the depth). No new `airgap.env` key.
2. Grant read access to all three entries, thorough included, whatever
   `LLM_REASONING_EFFORTS` offers. The interim advice to hold back thorough
   on a site without `xhigh` no longer applies.

API callers of `/v1/chat` may send `reasoning_depth` (`quick`, `standard`,
`thorough`) or the unchanged `reasoning_effort`, not both. Nothing is removed
from the extension surface.

## 2026-11-17 GH#1287 Pasted images in temporary chats, off by default

Open WebUI users can paste screenshots into a temporary chat once the site
turns images on; the reasoning model reads each image to search the manuals
and sees it when answering. Nothing changes until a site opts in: off, Rosetta
is declared not image-capable and requests for messages without attachments
are byte-identical to before. The docs Pipe still drops Open WebUI's
`<attached_files>` text, which appears only when a file is attached, and
uploads are off.
Two new optional `airgap.env` keys ([pasted images](deploy.md#owui-chat-images)):

1. Run `probe_gateway.py --probe-image` in the agent pod. Turn images on only
   after it prints `PASS`.
2. If its `image_tokens` is above 6144, set `LLM_IMAGE_TOKEN_RESERVE` to that
   figure, rounded up (256..65536).
3. Set `CHAT_IMAGES_ENABLED=true` and run `airgap:deploy`. The transcription
   call uses the lowest effort `LLM_REASONING_EFFORTS` offers, so no effort
   setting changes.

Nothing is removed from the extension surface.

## 2026-11-24 GH#1368 Answer selection and neighbour expansion on by default; five new keys

Candidate selection (#1309) and neighbour expansion (#1314) are on by default
(maintainer decision 2026-11-22, confirmed 2026-11-24). Every answer, chat and
console turn whose question names no identifier and is not a trap makes one
extra lowest-effort reasoning call over a 40-hit retrieval (none when there
are no more candidates than packed hits), and the packed hits' neighbours
within two pages join the prompt. Five new optional `airgap.env` keys
([default changes](deploy.md#default-changes-1368)):

1. `ANSWER_SELECT_ENABLED` and `ANSWER_EXPAND_ENABLED` (unset: on). Set one
   `false` and run `airgap:deploy` to switch that feature off (one site
   ablation arm each).
2. `CHAT_IMAGE_MAX_BYTES` (5242880), `CHAT_IMAGE_MAX_COUNT` (3) and
   `CHAT_IMAGE_MAX_PIXELS` (4194304): the agent's pasted-image limits, values
   unchanged. The browser and Pipe caps stay, so in Open WebUI only a lower
   value takes effect.

Confirm the reasoning key's rate limit and quota before the upgrade.
`CHAT_IMAGES_ENABLED`, `FEEDBACK_ENABLED` and rerank stay off. Nothing is
removed from the extension surface.

## 2026-11-25 GH#1077 Splunk team-tool gateway in the chart, off by default

The chart can deploy the Splunk gateway (ADR-0015) and register it in Open
WebUI as a tool server for a Team model. Nothing changes until a site opts in:
off, the render is unchanged. Enabling it adds one small pod
(`rag-splunk-gateway`) and gives Open WebUI one LiteLLM connection, limited to
the reasoning model, and the gateway as a tool server. New optional
`airgap.env` keys: `SPLUNK_GATEWAY_ENABLED`, `SPLUNK_GATEWAY_AUTH_MODE`,
`SPLUNK_GATEWAY_SECRET`, `SPLUNK_GATEWAY_CONFIG_FILE`, `SPLUNK_GATEWAY_CA_FILE`,
`SPLUNK_EGRESS_CIDRS`, `SPLUNK_EGRESS_PORT`, `SPLUNK_GATEWAY_IDP_EGRESS_CIDRS`,
`SPLUNK_GATEWAY_IDP_EGRESS_PORT`, the four `SPLUNK_GATEWAY_*` sizing keys,
`TEAM_TOOLS_GROUP_ID`, `TEAM_MODEL_EGRESS_CIDRS` and `TEAM_MODEL_EGRESS_PORT`.
To turn it on, follow the [site procedure](deploy.md#splunk-gateway-deploy):

1. The Splunk owner creates the token user, its role (the team's indexes,
   search only, `mcp_tool_execute`) and an encrypted MCP token.
2. Create the gateway Secret, add Open WebUI's LiteLLM key
   `openwebui-llm-api-key` to the `GATEWAY_API_KEY_SECRET` Secret (always, also with a
   shared `GATEWAY_API_KEY_SECRET_KEY`: validate and deploy refuse without it), and write
   the gateway configuration and the Splunk CA file at the site. Set the
   Splunk and LiteLLM egress CIDRs (and the IdP's in oidc mode).
3. Create the team group in Open WebUI and set `TEAM_TOOLS_GROUP_ID` to its id.
4. Set `SPLUNK_GATEWAY_ENABLED=true` (and `SPLUNK_GATEWAY_AUTH_MODE=bearer` for the
   pilot; the default stays `oidc`), run `airgap:deploy` and the site probe.
5. An admin turns the connection model into the Team model in the admin UI.

Nothing is removed from the extension surface.

## 2026-11-28 GH#1294 Read-only z/OS dataset reads: the FTP bridge in the chart, off by default

The chart can deploy the read-only z/OS FTP bridge (`rag-mcp-ftp`, ADR-0012) on
the agent image and point the agent's Docs-path reads at it. Until a site opts
in, nothing changes and the render stays as it was. New optional
`airgap.env` keys: `ZOS_READ_ENABLED`, `ZOS_READ_DRY_RUN`, `ZOS_READ_SECRET`,
`ZOS_BRIDGE_TOKEN_SECRET`, `ZOS_READ_AUDIT_SECRET`, `ZOS_READ_AUDIT_SECRET_KEY`,
`ZOS_READ_APPROVED_ROLES`, `ZOS_READ_DATASET_ALLOWLIST`, `ZOS_READ_ENABLED_TOOLS`,
`ZOS_READ_JES_JOBNAME_PREFIXES`, `ZOS_READ_JES_OWNER_PREFIXES`, `ZOS_FTP_HOST`,
`ZOS_FTP_HOST_IP`, `ZOS_FTP_PORT`, `ZOS_FTP_PASSIVE_PORTS`,
`ZOS_FTP_TRANSPORT_MODE`, `ZOS_FTP_PLAIN_ACCEPTED`, `ZOS_FTP_CA_FILE`,
`ZOS_FTP_ENCODING` and the four `ZOS_BRIDGE_*` sizing keys. The new chart
values are under `zosRead`. Turning it on needs the site prerequisites and
probes in the [site procedure](deploy.md#zos-read-deploy). Validate and deploy
refuse unless every Open WebUI sign-in and admin role is approved, and, with Open
WebUI on, unless the docs Pipe's audit-tag key Secret is set. They also
refuse with the console Route on, the agent NetworkPolicy off, or extra agent
namespaces, with Open WebUI off unless it is a dry run, with a `ZOS_*` name
that is not a key, and, with Open WebUI on, until the shipped docs Pipe carries
the audit tag (a release that contains #1397). With reads on and
`METRICS_ENABLED=true`, the agent admits no monitoring namespace and no agent
ServiceMonitor renders (ADR-0012 D3(c) amendment); in-namespace metrics stay.

Nothing is removed from the extension surface.

## 2026-12-02 GH#1400 z/OS dataset reads only for requests carrying the docs Pipe's secret

With z/OS reads on, the agent now plans a read only for a request that
carries a secret the docs Pipe holds (and its audit tag); any other caller
gets the ordinary manuals answer (ADR-0012 D3(e)). New `airgap.env` key
`ZOS_READ_PIPE_SECRET` (chart value `zosRead.pipeSecret.secretName`): an
operator-created Secret with data key `pipe-secret` (at least 32 characters
of A-Z a-z 0-9 _ -, no newline), referenced by the agent and Open WebUI. A
site with `ZOS_READ_ENABLED=true` must create it and set the key before the
next deploy: validate and deploy refuse reads on without it, with the key
missing or misshapen, or when it names another z/OS Secret. Rotation and the
recipe are in the [site procedure](deploy.md#zos-read-deploy). Nothing
changes with reads off.

## 2026-12-03 ADR-0019 The four local:colab tasks are retired

The Colab G4 lane is retired ([ADR-0019](adr/0019-retire-colab-pipeline.md)),
and its four development tasks leave with no successor. They never ran in the
gap or at the site; nothing there changes.

- removed `task_names:local:colab:initialize-fresh`; retired by ADR-0019
- removed `task_names:local:colab:prepare`; retired by ADR-0019
- removed `task_names:local:colab:run`; retired by ADR-0019
- removed `task_names:local:colab:stop`; retired by ADR-0019

## 2026-12-08 ADR-0017 A streaming chat turn that fails after its headers is HTTP 200

A streaming `/v1/chat*` turn now starts its response before its first
retrieval, so a retrieval failure, the deadline, a failed image read or an
unhandled fault before the answer is an error frame in a 200 stream, no
longer a 502, 504 or 500 ([metric contract](metric-contract.md#error-attribution-split-verified)).

- Operators: an alert or dashboard keyed on the HTTP status of `/v1/chat*` (a router or ingress 5xx rate, an access-log 5xx count, uvicorn's "Exception in ASGI application" line) no longer sees these failures; key it on `rag_requests_total{outcome!="ok"}` or on the agent's own log lines, which are unchanged.

## 2026-12-08 Site tunables: seventeen application Settings get operator keys

Seventeen bounded application Settings are now operator keys, the
[site tunables](deploy.md#site-tunables). Each key is the Setting's
environment name, is set in `airgap.env` or the environment, and is rendered
into the pods that read it only when it is set: `CHAT_STREAM_PROGRESS_ENABLED`,
`HTTP_CONNECT_RETRIES`, `RESEARCH_MAX_PACKED_EXCERPTS`, `RESEARCH_MAX_ROUNDS`,
`RESEARCH_MAX_SEARCHES`, `RESEARCH_PLAN_EXCERPT_CHARS`,
`RESEARCH_PLAN_MAX_EXCERPTS`, `RESEARCH_PLAN_MAX_TOKENS`,
`RESEARCH_STAGE_BUDGET_S`, `TOOL_RESEARCH_ANSWER_RESERVE_S`,
`TOOL_RESEARCH_DEADLINE_S`, `TOOL_RESEARCH_MAX_SEARCHES`,
`TOOL_RESEARCH_MAX_STEPS`, `TOOL_RESEARCH_MAX_ZOS_CALLS`,
`TOOL_RESEARCH_PLAN_MAX_TOKENS`, `TOOL_RESEARCH_STAGE_BUDGET_S`,
`ZOWE_MCP_TIMEOUT_S`. With none of them set, no values file, manifest or
output of validate, deploy, ingest or the dry run differs, apart from the
research-mode refusal in the last point below.

What an operator may notice:

- A value already present for one of these names in `airgap.env` or the
  environment was inert in earlier releases: nothing read it. It now applies.
  Validate and deploy refuse it with a fixed message when it is outside the
  key's range, and otherwise render it into the pod and list it under
  `Site tunables set:`. Before the first deploy of this release, look for
  these names in `airgap.env` and in the deploy shell's environment, and remove
  any that is not meant.
- `airgap:config -- show` gains one section,
  `[Site tunables (bounded; unset keeps the application default)]`, with one
  row per key: 19 lines with nothing set (a blank line, the heading and 17
  default rows). Nothing is removed from its output.
- A tunable given as `KEY=value` on an `airgap:*` task command line is refused
  with a fixed message that names the key; the command line never carried these
  names.
- With `RESEARCH_MODE_ENABLED=true`, validate and deploy now refuse, before
  any change, a request deadline the agent would refuse to start with:
  `REQUEST_DEADLINE_S` must be above the research stage budget plus the timeouts
  of one search (above 120 at the defaults, 125 with rerank on). Earlier
  releases accepted such a selection and the agent pods then exited at start-up.
  The chart's 270 s (the key unset) passes with every stage budget
  ([research mode](deploy.md#owui-research-mode)).

Nothing is removed from the extension surface.

## 2026-12-08 ADR-0011 Both team gateways on: one Team model per tool set

With `SPLUNK_GATEWAY_ENABLED=true` and `GITLAB_GATEWAY_ENABLED=true` together,
the site procedure used to put both tool servers on the one Team model
`team.<LLM_MODEL_REASONING>`. ADR-0010 TD1 and ADR-0011 D4 require one Team
model per tool set, so that a new chat with one Team model starts with that
model's tools only. With both gateways on, the chart now renders one
LiteLLM connection entry per gateway (the same endpoint and the same
`openwebui-llm-api-key`), and the model ids are
`team-splunk.<LLM_MODEL_REASONING>` and `team-gitlab.<LLM_MODEL_REASONING>`.
A site that runs the Splunk gateway in bearer mode: its next validate or deploy also
needs the new key of the Splunk section below (`SPLUNK_GATEWAY_APPROVED_ROLES`).
No `airgap.env` key or chart value is added by this change. With one gateway or none, every
render and script output is unchanged and `team.<LLM_MODEL_REASONING>` stays.

A site that runs both gateways, at its next `airgap:deploy`:

1. *What disappears.* The model id `team.<LLM_MODEL_REASONING>` leaves the
   model menu for everyone: its row stays in the database, not listed and
   applied to nothing. Until step 2 only admins see the two new connection
   models, so team members have no Team model. The deploy points at the admin
   step in one fixed line. It prints at every deploy with both gateways on,
   whether or not the step is done, because deploy does not see Open WebUI's
   model rows:

   ```text
   ==> Notice: both team gateways are on, so each tool set has its own Team model: team-splunk.<LLM_MODEL_REASONING> and team-gitlab.<LLM_MODEL_REASONING>. An admin edits each once, with its one tool server and Builtin Tools off (docs/deploy.md#team-models-both-gateways); deploy does not see model rows, so this line prints every time
   ```
2. *What to create.* In Admin > Settings > Models, edit
   `team-splunk.<LLM_MODEL_REASONING>` into "Team – Splunk" with the tool Splunk
   only, and `team-gitlab.<LLM_MODEL_REASONING>` into "Team – GitLab" with the
   tool GitLab only; each with native function calling, Builtin Tools off
   (under Features) and access for the team group only
   ([step 9](deploy.md#gitlab-gateway-deploy)).
3. *What to check.* Signed in as an admin, whose `/api/models` lists every
   model, check that no model lists both `server:mcp:splunk` and
   `server:mcp:gitlab`, and that each Team model's
   `info.meta.capabilities.builtin_tools` is `false`. No script checks this at a
   site: the acceptance checks run in the Kind lane only.
4. *Old chats.* A chat on `team.<LLM_MODEL_REASONING>` stays stored and opens
   on the user's default model. It continues to hold both tools' output, which
   is replayed to whichever model the user picks next. Tell team members to
   start new chats with the new models.

Two Team models separate the tool sets by default: a new chat with one Team model starts
with that model's tools only. The server enforces only the grant on each tool server, and
every team user holds both grants, so a team user can bring the two sets together. They
meet in one chat in at least four ways: the chat's tool menu (ticking the other tool server); both
Team models selected for one chat; a prefilled link that pre-ticks tool servers and fills
the prompt (the user still sends it); and changing the model, or `@`-mentioning the other
one, in a chat whose history holds the other tool's output (the tools are swapped, the
stored output is replayed to the new model). Nothing refuses these, and text injected
through one tool's output can then steer the other tool set, within what its gateway
allows. This is accepted because both tool sets are read-only, bounded by their gateways,
and return only what that user may already read (ADR-0015 E1 and ADR-0014 E4, which the
site attests for the team group). A lock is to be revisited before any tool that writes.
Details: [both gateways on](deploy.md#team-models-both-gateways).

Builtin Tools off is new in step 9 for a site with one gateway too: edit
`team.<LLM_MODEL_REASONING>` once and turn it off. No deploy line says so with
one gateway. With the switch on, Open WebUI's default, a Team model's browser
turn also carries Open WebUI's own tools, among them readers of the user's
other chats and tools that write the user's Open WebUI calendar and task
list; off, the model also loses Open WebUI's clock tools, its ask-the-user
prompt and its task list, and a file an admin attaches (checked for files that
are not images) no longer reaches the model ([why](deploy.md#team-model-builtin-tools)).

A site that runs one gateway and turns on the second later gets the same change
of model ids at that deploy, and does steps 2 to 4 then. A row stored under
`team.<LLM_MODEL_REASONING>` is applied again, tools and grant as stored, if
the site returns to one gateway: check that it then names one tool server.

Nothing is removed from the extension surface.

## 2026-12-08 ADR-0015 Splunk gateway in bearer mode refuses a deployment people outside the team could reach

With `SPLUNK_GATEWAY_ENABLED=true` and `SPLUNK_GATEWAY_AUTH_MODE=bearer`,
validate, deploy and a direct chart render now refuse, before any cluster
change, a configuration that does not meet the bearer-mode guard (ADR-0015 D7,
ADR-0014 D4 guard (b)), as they already do for the GitLab gateway. New optional
`airgap.env` key `SPLUNK_GATEWAY_APPROVED_ROLES` (chart value
`teamTools.splunk.approvedRoles`): the Open WebUI roles approved as team roles
for this gateway, comma-separated, exact names.

A site that already runs the Splunk gateway in bearer mode must set the key
before its next `airgap:validate` or `airgap:deploy`:

1. List every `OPENWEBUI_OIDC_ADMIN_ROLES` value in
   `SPLUNK_GATEWAY_APPROVED_ROLES`, after confirming at the site that every
   holder is a team member (the E1 premise).
2. If `TEAM_TOOLS_GROUP_ID` is empty, list every `OPENWEBUI_OIDC_ALLOWED_ROLES`
   value as well.
3. If an admin role is held outside the team, it cannot be approved: narrow
   `OPENWEBUI_OIDC_ADMIN_ROLES` to team roles, or run the gateway in oidc mode.

Until then validate and deploy stop with a fixed message that names the key and
no role; the running release is not touched. A role listed for the GitLab
gateway (`GITLAB_GATEWAY_APPROVED_ROLES`) or for z/OS reads
(`ZOS_READ_APPROVED_ROLES`) does not count for Splunk. Nothing changes with the
gateway off or in oidc mode. The [site procedure](deploy.md#splunk-gateway-deploy)
has the two accepted forms. Nothing is removed from the extension surface.

## 2026-12-08 ADR-0017 Tool research is admitted on a Pipe secret of its own

The agent now takes a tool-research request only with a secret of the mode's
own, not the z/OS read's (ADR-0017 D4). The docs Pipe sends it, with the
user's audit tag, in the header pair the z/OS read uses, on the tool-research
entry's calls only; the other entries send what they sent before. So the
manuals search can run with z/OS reads off. New `airgap.env` keys:

- `TOOL_RESEARCH_PIPE_SECRET` (chart value
  `toolResearch.pipeSecret.secretName`): an operator-created Secret with data
  key `pipe-secret` (at least 32 characters of A-Z a-z 0-9 _ -, no newline),
  referenced by the agent and Open WebUI. Required whenever
  `TOOL_RESEARCH_TOOLS` lists a tool. Its value must not be the z/OS read's
  Pipe secret: on live runs with the mode on (not in a dry run), validate and
  deploy compare the two whenever both keys are set, with z/OS reads on or
  off, and refuse one value in both (`E_TOOL_RESEARCH_PIPE_SECRET_REUSED`).
- `TOOL_RESEARCH_AUDIT_SECRET` and `TOOL_RESEARCH_AUDIT_SECRET_KEY` (chart
  values `toolResearch.auditKey.secretName` and `toolResearch.auditKey.key`,
  default data key `audit-key`): the audit-tag key for the mode while z/OS
  reads are off, required then with a tool listed. With z/OS reads on the tag
  key stays the read's (`ZOS_READ_AUDIT_SECRET`) and this key stays empty, so
  a user has one tag on every audit line.

**A site that already runs the mode** (`TOOL_RESEARCH_ENABLED=true` with a
tool listed) must create the Secret and set `TOOL_RESEARCH_PIPE_SECRET` before
its next deploy; the recipe is in the
[site procedure](deploy.md#owui-tool-research). Until then validate and deploy
stop before any change with:

```text
TOOL_RESEARCH_TOOLS lists a tool without TOOL_RESEARCH_PIPE_SECRET: the agent answers a tool-research request only with the entry's own Pipe-held secret (ADR-0017 D4). Create the Secret (key pipe-secret) and set it, or clear TOOL_RESEARCH_TOOLS
```

During that deploy, between the agent's rollout and the install of the new
docs Pipe, the tool-research entry answers its fixed text ("Tool research is
not available in this deployment. Choose another Rosetta model and retry.");
every other entry is unaffected.

**What changes for the z/OS read.** A z/OS read made inside a tool-research
turn no longer asks for the z/OS read's Pipe secret. Revoking the z/OS Pipe
secret no longer stops a tool-research read. Switching z/OS reads off, or
removing `dataset_read` from the tool list, does. The read's other guards are
unchanged and still refuse at validate, render and deploy: the approved roles,
no agent Route, the agent NetworkPolicy with no extra namespace, and the audit
key. The ordinary Docs read is unchanged and still needs
`ZOS_READ_PIPE_SECRET`. With `manuals_search` alone listed, a tool-research
turn reads no dataset, also with z/OS reads on. This rule is the build's, pending the maintainer's approval (ADR-0017 D4).

Nothing is removed from the extension surface.

## 2026-12-09 The docs Pipe and the rating Action have one copy, in the chart

`integrations/openwebui/docs_pipe.py` and `integrations/openwebui/rating_action.py`
are gone; `integrations/` no longer exists. Their byte-identical copies
`charts/mainframe-rag/files/openwebui/docs_pipe.py` and `rating_action.py` are
now the only ones, and every reader uses them: the chart, the Open WebUI dev and
acceptance lanes, the two-turn evaluator (it refuses with
`FAIL: Open WebUI Pipe not loadable (charts/mainframe-rag/files/openwebui/docs_pipe.py in the evaluator checkout)`
when the file is missing) and the tests. No byte of either file and no rendered
object changes; the deployed Function and its sha256 are the same.

**Gap maintainer.** A gap patch or merge request that edits
`integrations/openwebui/` must move its edit to the chart path. The release
allow-list now refuses the two chart files by name, with the reason the
`integrations/` directory had, so a gap release still cannot change the Pipe
or the Action ([gap release runbook](runbooks/gap-release.md)).

Nothing is removed from the extension surface.

## 2026-12-09 ADR-0018 Agent Route and OAuth sidecar retired

No Route reaches the agent any more (ADR-0018).
The chart no longer renders the `rag-agent` Route, its ServiceAccount, the
oauth-proxy sidecar, Service port 8443 or the router's NetworkPolicy rule, and
the bundle no longer carries the sidecar image. Open WebUI and `/ui` inside
the cluster are unchanged. Before upgrading:

1. Check for an agent Route: `oc -n <namespace> get route rag-agent`. If it
   exists, deploy deletes the chart-owned Route before the release; a Route of
   that name the release does not own is refused.
2. Remove `AGENT_ROUTE` from `airgap.env`. Any value, `false` included,
   now stops validate and deploy before any cluster call.
3. Run `airgap:deploy`. After the rollout it deletes the service-CA Secret
   `rag-agent-tls`. If the old release mounted `rag-agent-oauth-cookie`,
   deploy keeps it, because a rollback to the previous bundle needs it, and
   prints its delete command.
4. Once this release is accepted, delete the cookie Secret
   (`oc -n <namespace> delete secret rag-agent-oauth-cookie`). The next
   validate or deploy refuses while it exists and no release mounts it. The
   registry copy of `openshift4/ose-oauth-proxy` is yours to prune.

- removed `airgap_env_keys:AGENT_ROUTE`; migration: retired-key in `scripts/airgap/model_config.py`
- removed `chart_values:mainframe-rag:route.enabled`; retired by ADR-0018
- removed `chart_values:mainframe-rag:images.oauthProxy.digest`; retired by ADR-0018
- removed `chart_values:mainframe-rag:images.oauthProxy.pullPolicy`; retired by ADR-0018
- removed `chart_values:mainframe-rag:images.oauthProxy.repository`; retired by ADR-0018
- removed `chart_values:mainframe-rag:images.oauthProxy.tag`; retired by ADR-0018
- removed `bundle_layout:member oauth-proxy-image.tar`; retired by ADR-0018
- removed `bundle_layout:manifest oauth_proxy`; retired by ADR-0018
- removed `bundle_layout:manifest oauth_proxy_digest`; retired by ADR-0018
- removed `bundle_layout:manifest oauth_proxy_config_digest`; retired by ADR-0018

## 2026-12-09 ADR-0018 The operator console is removed

The agent no longer serves the operator console: `/ui` and every path under
it answer the standard 404 envelope, and the chart value `ui.enabled` and the
agent's `UI_ENABLED` setting are gone. Open WebUI is the only front end;
`/v1/answer`, `/v1/chat`, `/v1/chat/completions`, `/v1/search` and
`/v1/feedback` are unchanged. Feedback records the console wrote stay
readable, reportable and exportable until retention drops them. The RED
metrics no longer carry `endpoint="console"`; a dashboard that filters on it
shows an empty series.

The operator's one edit: remove `UI_ENABLED` from `airgap.env`. Any
non-empty value, `false` included, now stops validate, deploy and prove
before any cluster call with the retired-key message:

```text
retired airgap.env keys are set and no longer read; apply the migration or empty/remove each key before any cluster change:
  UI_ENABLED (retired in 8a5e606): remove it; the operator console was removed and Open WebUI is the only front end
```

Release values that still set `ui.enabled` are refused by the values mapper
and by the chart schema.

- removed `airgap_env_keys:UI_ENABLED`; migration: retired-key in `scripts/airgap/model_config.py`
- removed `chart_values:mainframe-rag:ui.enabled`; retired by ADR-0018
## 2026-12-08 Ingest takes text documents beside PDFs; every corpus is re-embedded once

Ingest now walks UTF-8 Markdown (`.md`) files beside PDFs and stores their
text as written, in any script
([adding documents](install_and_ops.md#adding-documents),
[ingest §2](ingest.md#2-parsing-and-metadata-ibm_pdfpy)). Four site tunables
are added, read by the ingest Job only: `INGEST_TEXT_MD_ENABLED` (default
true), `INGEST_TEXT_TXT_ENABLED` (default false), `INGEST_MAX_TEXT_BYTES` and
`INGEST_MAX_TEXT_LINE_CHARS`.

What an operator does:

- **Re-embed, before the deploy.** The extraction rules version changes, so a
  corpus written by an earlier release refuses an ordinary ingest, and this
  release's agent refuses that corpus. Build the new generation first:
  set `INGEST_REINGEST=true`, `CORPUS_PVC` and `INGEST_TIMEOUT=86400` and run
  `airgap:pipeline`, which ingests while the earlier release answers, then
  deploys ([upgrade across a rules change](install_and_ops.md#upgrade-across-a-rules-change)).
  For a long re-embed add the new key `INGEST_HOLD_BEFORE_SWITCH=true` (ingest
  Job, default false, a fifth new row under the site tunables heading): the run builds, seals and verifies the new generation
  and stops before the switch with nothing deployed, the earlier release still
  answering; later, at the console, the same pipeline without the key embeds
  nothing, verifies the build again, switches and deploys. Change nothing
  under the corpus between the two runs: a changed corpus is refused. A rerun
  after the switch (a run killed before the deploy) deploys and embeds
  nothing; going back refuses a generation that never served. An ordinary
  ingest of this release while the earlier generation serves is refused before
  any write (no publish-state file, no copy), so the earlier release's own
  ingest keeps working.
  `airgap:deploy` alone refuses (`E_RULES_CHANGED`) before any change; after going
  back, with this release's generation kept, it and `airgap:pipeline` name the forward
  re-point instead and build nothing.
  Answers stop from the alias switch until this release's agent is Ready
  (minutes). Remove `INGEST_REINGEST` afterwards. Both generations stay in
  Qdrant; going back is `retire_legacy.sh --rollback --to <earlier generation>`,
  then the earlier release's deploy. No PDF's chunks or chunk ids change,
  and no stored field of a PDF other than `rules_v`.
- **Look for `.md` files under the corpus root before that run.** Each one is
  now a document. A note whose name can be a doc id (two or more parts, such
  as `meeting-notes.md`) is ingested and citable; only a name that cannot be
  a doc id (one part such as `README.md`, a blank or a Hebrew letter in the
  name) is refused and fails the run. Move out every `.md` that is not a
  document, or set `INGEST_TEXT_MD_ENABLED=false` to keep ingesting PDFs
  only.
- **A Markdown source beside the PDF converted from it** (same stem) stops the
  run before anything is written (`text_pdf_same_stem`, naming both files).
  For the upgrade run, move the `.md` out of the corpus: the PDF stays as it
  is. To store the text instead, after the upgrade, remove the `.pdf` and
  retire its doc id in an ordinary run with the `.md` still out of the
  corpus, then place the `.md` again in the next run
  ([adding documents](install_and_ops.md#adding-documents)).
- **Header-block fields.** A Markdown document that opens with the Word
  migration tool's header block stores its Kind, Area, Audience, Owner,
  Status, Reviewed, Review by and Source values, and its English title and
  summary lines when present, as fields on every chunk (`header_kind` ...
  `header_english_summary`) as well as text, with Source also split into
  its file name, digest and migration date when that date is as the tool
  writes it (`YYYY-MM-DD` or `not stated`). Every chunk of a text document
  records how it was read (`text_kind`). `text_check plan` reports per file
  whether the block was recognised (or is one stray blank from it,
  `near_form`), whether Source splits, and how many fields it gives. Nothing
  filters, ranks, answers or cites with them yet. They ride this re-embed, so
  a later index or filter on the keys as stored needs none; a change to their
  names, form, values or recognition would need another. A document without
  the block in exactly that form stores no field and is ingested as before
  ([ingest §2](ingest.md#2-parsing-and-metadata-ibm_pdfpy), "Header block
  fields").
- `airgap:config -- show` gains four rows under the site tunables heading.

Nothing is removed from the extension surface. The text-to-PDF converter is
unchanged.

## 2026-12-09 Identifiers from a chunk's heading and beside Hebrew letters; embed recipe under the rules version

What an operator does:

- **Re-embed.** The extraction rules version changes. This rides the one
  re-embed the text-document change already needs: run the first ingest of
  this release with `INGEST_REINGEST=true`. No chunk text, chunk id, ordinal or
  `chunk_type` changes.
- **What changes.** A chunk's `message_ids` and `members` also hold the
  identifier its own outline leaf (a bookmark or a Markdown heading) names,
  when the leaf names exactly one; a chunk of a text document with no outline
  leaf of its own takes the document's file name instead, under the same
  rule. A converted member library's chunks carry the member's name, a member
  stored as its own text file (`SITE-PARMLIB-IEASYS03.txt`) carries its
  name, and a message entry's later chunks the entry's id. A range heading
  (`ID - ID`), a PDF's title, a cut title and the lead lines of a PDF without
  an outline add nothing. A question naming a member
  now finds the member through the identifier filter also when a manual chunk
  names it; before, the member's own chunks were filtered out. On the local
  manuals 172 of 235,086 chunks gain an identifier
  ([ingest §4](ingest.md#4-chunking-chunkpy)).
- **Identifiers beside Hebrew.** A message id, member or completion code
  written straight after a Hebrew letter (`בIEASYS00`, `הIEA500I`) is now
  read, in stored chunks and in questions alike. Only a Hebrew letter does
  this: beside any other letter or digit (accented Latin, other scripts) an
  identifier is not read, as before, and Hebrew points are not letters. Every identifier read before
  is still read; on the local manuals no chunk changes
  ([retrieval Appendix A](retrieval.md#appendix-a--identifier-patterns)).
- **The embedded string's recipe is now under the rules version.** No
  embedded string changes; a later edit to the recipe changes the extraction
  rules version, so it can no longer be resumed into a collection built with
  the old one ([ingest §9](ingest.md#9-orchestration-run_ingestpy-inventorypy)).

Nothing is removed from the extension surface.

## 2026-12-09 Site tunable DENSE_QUANTIZATION: the dense quantization of a new generation

One new [site tunable](deploy.md#site-tunables) of the ingest Job,
`DENSE_QUANTIZATION` (`scalar_int8`, the default, or `turboquant_bits4`),
selects the dense quantization a new data generation is created with. Unset, the
collections an ingest run creates are the same INT8 ones as before. See
[dense quantization](deploy.md#dense-quantization).

What an operator may notice:

- Every publish run logs one more line, `action: dense_quantization`, with the live
  generation's form and the selected one, and a second after a cutover with the
  published generation's form. A held build, and a recorded build switching in a form
  the key no longer asks for, log a third before the hold or the switch, naming the
  `candidate` and its form. Existing lines are unchanged.
- The key's decisions come after the existing ones
  ([what a publish run builds](ingest.md#what-a-publish-run-builds)): across an
  extraction-rules change the re-embed creates the new generation in the key's form,
  one build, and nothing is carried from the other rules' generation; with
  `INGEST_REINGEST` still set after its re-embed published, a key change builds by
  clone and carry and embeds nothing (the run logs `reingest_spent` with the `build`
  it starts). After a hand re-point to a generation of the other form, set
  the key to that form before the next ingest run, or the run builds the key's form
  again.
- `generations.sh list` prints a `DENSE_QUANTIZATION <form>` line under each
  generation and a `dense_quantization` field in its JSON form.
- With the key set to a form the live generation does not have, an ingest run over an
  unchanged corpus builds and publishes a new generation instead of re-verifying the
  live one. Every change of the key builds one more full-size generation (a copy of
  live), two if changed while a candidate is held; each stays until disposed of.
- With the key unset, a publish run reads the collection configuration up to three
  more times than before (once on a recheck, twice on a fresh publish, three times on
  a publish that clones): reads only.

## 2026-12-09 ADR-0021 The flat-collection migration stages are retired

`airgap:retire-legacy` (`scripts/airgap/retire_legacy.sh`) keeps only going
back across an extraction-rules change: `--rollback --confirm mainframe_manuals
--to <generation>`, unchanged. The stages that migrated release d53595e's plain
collection, and `--rollback` without `--to`, refuse before any cluster call
with `E_LEGACY_RETIRED`. The preflight's `E_LEGACY_COLLECTION` and
`E_ROLLED_BACK` keep their codes and opening sentences; their remedy now names
5bdf0ece as the last release with the migration. A direct upgrade is supported
from release 2cd8f67d or later. Nothing to do on an install that serves a
generation.

- removed `script_flags:retire_legacy.sh --stage`; retired by ADR-0021
- removed `script_flags:retire_legacy.sh --space-verified`; retired by ADR-0021
- removed `script_flags:retire_legacy.sh --no-keep-ok`; retired by ADR-0021

## 2026-12-09 Identifier lookups of a long pasted message, off by default

Five new [site tunables](deploy.md#site-tunables) of the agent,
`IDENTIFIER_LOOKUPS_ENABLED`, `IDENTIFIER_LOOKUPS_MAX`, `IDENTIFIER_LOOKUPS_CONCURRENCY`,
`IDENTIFIER_LOOKUPS_BUDGET_S` and `IDENTIFIER_LOOKUPS_PACKED_EXCERPTS`, switch on and bound
one exact lookup per identifier of a long pasted message and the line that opens such an
answer: `No supplied excerpt has an entry for: <identifiers>.` and
`Not checked (too many identifiers or out of time): <count>.`, each only when it applies
([identifier lookups](deploy.md#identifier-lookups)). Unset, no
values file, manifest, answer or output of validate and deploy differs.

What an operator may notice:

- A value already present for one of these names in `airgap.env` or the environment now
  applies; remove any that is not meant before the first deploy of this release.
- `airgap:config -- show` lists five more rows under the site tunables section.

Nothing is removed from the extension surface.

## 2026-12-09 ADR-0012 A library on the z/OS read allowlist admits each of its members by exact name

ADR-0012 is accepted, and its D2 is amended: beside the exact list, a new
optional `airgap.env` key `ZOS_READ_LIBRARY_ALLOWLIST` (chart value
`zosRead.libraryAllowlist`, bridge variable `MCP_LIBRARY_ALLOWLIST`) names
whole libraries, such as a PROCLIB or a PARMLIB, by exact partitioned dataset
name. A request for one named member of a listed library, `LIB(MEMBER)`, is
read; the bare library, a listing, a wildcard, a prefix match and any other
name are still refused, and each read is still one `RETR`. An entry that names
a member, a wildcard, a quote or a relative generation is refused at validate
and render. With z/OS reads on, at least one of the two lists is required; with both
empty the refusal message is unchanged. Unset, nothing changes: the key is
empty by default, the bridge Deployment renders as before, and the existing
exact list works as it did. Every member of a listed library, including one
added later, is readable by every sign-in holder: list a library only after
the premise review ([what the bridge may read](deploy.md#zos-read-deploy)).

Validate and deploy now refuse an `airgap.env` whose
`ZOS_READ_DATASET_ALLOWLIST`, `ZOS_READ_LIBRARY_ALLOWLIST`,
`ZOS_READ_JES_JOBNAME_PREFIXES` or `ZOS_READ_JES_OWNER_PREFIXES` value,
after sourcing, differs from the one literal written on its one assignment
line, with reads on or off: `sh` changed such a value while sourcing the file
(`TEAM.A$#B.LIB` became `TEAM.A0B.LIB`), so the bridge got a name the
operator never wrote. Before the next run, write each of these values once,
on one line, single-quoted when it holds `$`; forms that worked before are now
refused: a list spread over several lines (even single-quoted), a
`readonly` assignment, a trailing `;`, two assignments on one line, a
self-default such as `KEY="${KEY:-...}"`, and a `#` glued to the closing
quote (which `sh` folded into the name). Values from the process
environment alone are not checked.

Nothing is removed from the extension surface.

## 2026-12-10 The site book: Word properties into the header, a Version field, the book check and the currency line

The Word tool (`docx_unify`) fills Owner and the new Version line from the
Word document's properties: the settings key `header_properties` lists, per
field, the property names to try in order (custom properties by name; `core:`
for the core creator, lastModifiedBy, revision and version). The defaults are
`Owner`, `Document owner` and two Hebrew names for Owner, and `Version`,
`Document version`, two Hebrew spellings and `core:version` for Version. A
render option still wins; a property wins over `header_defaults`. The report's
`header_from` says where each value came from. The lines file keeps only the
core properties the mapping names (by default the version, never who made or
last saved the file unless mapped). Extract each document again, with the
settings file the render uses: a lines file from an earlier release carries
no core property values.

The unified form gains a `Version:` line after the three field lines, and
ingest stores it as `header_version` on every chunk. The extraction rules
version changes: the next release re-embeds every corpus, as the upgrade
across a rules change describes ([install and ops](install_and_ops.md#upgrade-across-a-rules-change)).
A block without the Version line keeps its other fields. Render with this
release's tool only for this release's ingest: an earlier ingest reads a block
holding the Version line as out of form and stores none of its fields.

`python -m mainframe_rag.tools.book_check FOLDER --listing FILE` reads a
folder of unified documents before ingest and prints counts of owned,
versioned and stated-status documents, of procedures present twice (equal
titles; the highest version current, the others superseded) and of documents
that only share a Source file name (possibly one procedure, never ordered).
The listing names what links each pair. Read-only and never an ingest gate.

Site tunable `ANSWER_CURRENCY_LINE_ENABLED` (off by default): a chat answer
citing a document with a stored header ends with one code-written line per
such document, its version, owner and status, each shown as stored in an
inline code span, before the citations ([deploy](deploy.md#currency-line)).
Unset, nothing changes.

Nothing is removed from the extension surface.

## 2026-12-10 Tables stored as tables; the Job watcher ends when stopped; the status names live sources

Ingest types a run of table rows as `table` and splits it between rows. Each
further chunk of a table opens with the table's first row; a table written one
row per paragraph carries none. A blank line ends a table. A row of at most
3,500 characters is never split, and a longer row is cut by size
([ingest](ingest.md)). A document without table rows is stored as before.
The extraction rules version changes. This rides the one re-embed the
text-document change already needs
([install and ops](install_and_ops.md#upgrade-across-a-rules-change)).
Known limit: bar-delimited text that is not a table (long ASCII boxes,
in-stream records delimited by bars, shell pipelines with a bar at both line
ends) is typed `table` too; no text is lost.

The watcher of a one-shot Job (`airgap:ingest`, a generation build) no longer
hangs when a stop, or the Job's end, arrives while one of its helper processes
is starting. Exit codes and operator messages are unchanged. At a stop the
launcher writes a small record, `dist/<job>-stopping.<launcher pid>`, and
removes it when it ends; a launcher killed outright can leave one behind, and
a record whose launcher is no longer running can be deleted.

The Docs chat's final status states every live source whose text reached the
prompt, per source, with a count from two: "Includes a Splunk observation —
live text, not a manual citation", "Includes 2 z/OS observations — live text,
not manual citations". A single z/OS read reads as before; two z/OS reads
showed "a z/OS observation" and now show the count. A turn whose calls brought
no text adds nothing ([agent](agent.md#openwebui-docs-pipe)).

Nothing is removed from the extension surface.

## 2026-12-10 Several dense embed requests in flight per ingest worker, off by default

A new site tunable of the ingest Job, `EMBED_REQUEST_STREAMS` (1..16,
default 1), sets how many dense embed requests each ingest worker keeps in
flight; the embedding endpoint then sees up to `INGEST_WORKERS` times that
many ([ingest](ingest.md), [deploy](deploy.md#site-tunables)). Unset or 1
sends one request at a time, as before. Vectors, their order, chunk identity
and the rules version are unchanged, so it needs no re-embed. A failed request
still fails the document, with no retry.

Nothing is removed from the extension surface.

## 2026-12-10 Every stored point records the digest of what it embedded

Each chunk point stores one new payload field, `dense_input_sha256`: the
SHA-256 of the exact string the dense embedder was sent for it, contextual
prefix included when one was used
([ingest](ingest.md#dense-input-digest)). It is a record only: nothing
filters, ranks or decides on it, it is never logged, and no vector, point id,
chunk key, `chunk_type` or default changes. The rule saying which leg takes the
contextual prefix moves into the rules module that builds the embedded string.
The extraction rules version changes, because the stored payload and that
module change. This rides the one re-embed the text-document change already
needs ([install and ops](install_and_ops.md#upgrade-across-a-rules-change)); a
generation built before it is refused by an ordinary ingest and rebuilt by
`--reingest`, as for any rules change. Stored vectors are not reused across
rules versions: every rules change still re-embeds every chunk.

Nothing is removed from the extension surface.

## 2026-12-11 A stored reading position, and a reading window around each hit (off)

Every chunk point stores one more payload field, `reading_position`: the chunk's place in
its document's reading order, 0 to n-1, across sections and pages
([ingest](ingest.md#reading-position)). It is integer-indexed and changes no point id,
vector, `chunk_type`, chunk key or default. It shares one rules-version change with the
dense-input digest above, approved by the maintainer as one change: an ordinary ingest of a
generation built before it is refused until `--reingest` rebuilds it, and the site
re-embeds once for both.

Four site tunables, off by default: `ANSWER_WINDOW_ENABLED`, `ANSWER_WINDOW_PER_SIDE` (1 to
32, default 8), `ANSWER_WINDOW_BUDGET` (0 to 1024, default 256) and `ANSWER_WINDOW_HITS` (1 to
100, default 8). On, one of the first `ANSWER_WINDOW_HITS` retrieved hits, in packing order,
whose document stores the position on every point gets the chunks within N positions either
side, read by one filtered query, instead of the two-page walk; the hit's product and version
scope still holds, and a document without the position keeps the walk. The prompt budget
never gives a window chunk a retrieved hit's room, and drops the farthest first
([agent](agent.md#reading-window), [deploy](deploy.md#reading-window)). Off, every answer is
unchanged.

Nothing is removed from the extension surface.

## 2026-12-11 Tag characters are not stored

Ingest no longer stores the Unicode tag block (U+E0000-E007F), invisible
characters that can spell text no reader sees
([ingest](ingest.md#text-documents-text_docpy)). The page-text sanitizer drops
them from every PDF page, title, bookmark, page label and text document; Hebrew
text, the direction marks, variation selectors and the soft hyphen are stored as
before. A text document's headings, fences, escapes and header block are read
as before, with the tags in place, so a line that starts with a mark only once
its tags are gone stays text. Markdown comments are stored as text, as before.
Ingest logs one `hidden_text_dropped` line with the count for a document that
had tags, and `text_check plan` reports it; the dropped text is never logged.
The rule is fixed, not a site key. A document without tag characters stores the
same chunk ids, chunk types, payload and vectors as before. The extraction
rules version changes; this rides the same re-embed as the stored dense-input
digest ([install and ops](install_and_ops.md#upgrade-across-a-rules-change)).

Nothing is removed from the extension surface.

## 2026-12-11 Research turns may keep candidate selection, off by default

A new measured site tunable of the agent, `RESEARCH_SELECT_ENABLED` (default
false), lets a research-mode turn keep candidate selection while
`ANSWER_SELECT_ENABLED` is on. The turn's first search is then the selected
list, the planning call reads it in that order and follow-up hits append after
it. Selection still bypasses for its other reasons (an identifier or abend
code, a trap, tool research, too few candidates). The selection call spends
the research stage budget (`RESEARCH_STAGE_BUDGET_S`), so the start-up bound
on `REQUEST_DEADLINE_S` is unchanged; a call the budget cuts packs the fused
order, with the new selection reason `stage_budget` on the root span
([agent](agent.md#research-mode), [deploy](deploy.md#research-select)).
Unset, research turns behave exactly as before. A nightly evaluation charges
the selection call to research turns when the key is on. The rule change is
proposed as an amendment of ADR-0013 D1.

Nothing is removed from the extension surface.

## 2026-12-08 GitLab team gateway, off by default

A read-only GitLab gateway with one team token (ADR-0014), offered through its
own Team model like the Splunk gateway. Fourteen `GITLAB_GATEWAY_*` keys;
`GITLAB_GATEWAY_ENABLED` is off by default. To switch it on, follow
[deploy](deploy.md#gitlab-gateway-deploy). With every key at its default nothing
renders and no behaviour changes.

Nothing is removed from the extension surface.

## 2026-12-09 One read-only command proves the serving release

`sh scripts/airgap/prove.sh` tells you whether the release you applied is the
one serving ([deploy](deploy.md#prove)). Run it after each deploy as the
namespace login that deployed. That login needs `pods/exec` and `list`/`get` on
Secrets. Nothing else changes.

Nothing is removed from the extension surface.

## 2026-12-09 Scheduled site evaluation, off by default

With `SITE_EVAL_ENABLED=true` the chart adds a nightly CronJob that measures
answer quality at the site and never applies anything (ADR-0020). It has eight
more `SITE_EVAL_*` keys for its window, load limits and arms
([deploy](deploy.md#scheduled-site-evaluation),
[eval](eval.md#scheduled-evaluation-at-a-site)). Unset renders nothing, and no
behaviour changes.

Nothing is removed from the extension surface.

## 2026-12-10 Wider ceilings for existing tunables; the trim loop stops sooner

The ranges of answer-path Settings are raised, among them the model window
(up to 1,048,576), output reserves, excerpts, prior-turn characters, research
and tool-research rounds, 900 s stage budgets and six z/OS reads
([ceilings](agent.md#answer-path-ceilings)). `ANSWER_SELECT_CANDIDATES`,
`ANSWER_EXPAND_BUDGET` and `ANSWER_EXPAND_PER_HIT` become site tunables. No
default changes, and no action is needed. One change applies at the defaults: a
prompt whose count does not fall over three trim rounds gets the same
`prompt_budget_exceeded` refusal sooner.

Nothing is removed from the extension surface.

## 2026-12-10 Whole-document reading, off by default

With `READ_WHOLE_ENABLED=true`, an answer packs the whole text document a hit
comes from. A converted library's members are read whole only when the library
is listed in `READ_WHOLE_LIBRARIES` (unset: none); an unlisted manual is not, and
a manual listed there is read by section ([libraries](deploy.md#read-whole)). Seven more `READ_WHOLE_*` keys bound it
([deploy](deploy.md#read-whole), [agent](agent.md#read-whole)). It needs no
re-embed. Unset renders nothing, and every answer is unchanged.

Nothing is removed from the extension surface.

## 2026-12-10 State of play, off by default

`STATE_OF_PLAY_ENABLED=true` adds the docs Pipe entry "State of play", which
writes an unverified draft of a chat. An admin grants the entry after the
deploy. `STATE_OF_PLAY_MAX_TOKENS` and `STATE_OF_PLAY_ZOS_STRIP_ENABLED` tune
it ([deploy](deploy.md#state-of-play), [agent](agent.md#state-of-play)). Unset
renders nothing and the docs Pipe is unchanged; an API request that carries the
field gets the fixed refusal `state_of_play_disabled`.

Nothing is removed from the extension surface.

## 2026-12-10 Name phrase index and the name sweep, off by default

`INGEST_TEXT_PHRASE_INDEX_ENABLED=true` makes the next ingest run build a
generation with a full-text index on the stored text. It needs no re-embed
([ingest](ingest.md#dotted-name-phrase-index)). After that run publishes,
`RETRIEVE_NAME_PHRASE_ENABLED` matches data set names as a phrase
([retrieval](retrieval.md#dotted-name-phrase)), and `NAME_SWEEP_ENABLED`
serves `POST /v1/where-used` ([rollout](deploy.md#name-sweep-rollout)). Unset,
nothing is built or served and no behaviour changes.

Nothing is removed from the extension surface.

## 2026-12-10 ROUTE_TIMEOUT_S: the Open WebUI Route timeout is a site key

`ROUTE_TIMEOUT_S` (1..3600, unset 300) sets the Route timeout. Validate keeps
every deadline below it ([deploy](deploy.md#route-timeout)). Raise it first
whenever you set a request deadline of 300 s or more. Unset, every render is
unchanged.

Nothing is removed from the extension surface.

## 2026-12-11 Hebrew question keys, off by default

Five agent keys change how Hebrew questions are read.
`QUERY_HEBREW_PREFIX_VARIANTS_ENABLED`, `QUERY_HEBREW_PREFIXES` and
`QUERY_HEBREW_VARIANT_MAX_TERMS` add attached-prefix forms to the sparse query
([retrieval](retrieval.md#hebrew-prefix-variants)).
`QUERY_HEBREW_MARKERS_ENABLED` reads Hebrew comparison and complexity words
([agent](agent.md#query-complexity)), and `QUERY_HEBREW_TRAP_SCREEN_ENABLED`
Hebrew trap wordings ([retrieval](retrieval.md#5-injection-screen)).
Unset, every question is read as before.

Nothing is removed from the extension surface.

## 2026-12-11 The candidate-selection prompt's text changed

Candidate selection is on by default, so this applies with no key set. The
selection prompt now frames the candidates as untrusted data, not instructions,
and neutralises frame delimiters in them and in the searched question
([selection](agent.md#candidate-selection)). No key changes the text and no
action is needed.

Nothing is removed from the extension surface.

## 2026-12-12 Site search templates may be offered to tool research, off by default

A Splunk gateway template may now carry `"offer_to_agent": true`: the gateway
then also serves it to the agent's caller, and tool research's `splunk_search`
offers it beside the four SMF templates, under a heading that says the site's
operators wrote it. The model names the template, its typed parameters and a
window (`earliest`, `latest`); the gateway composes the search, as for the
Team model. A marked template must stay inside fixed bounds (identifier, enum
and integer parameters only, at most 6, bounded descriptions, an `example`
argument set, no macro call while `allow_unverified_macros` is true, at most 12
marked), checked when the configuration loads: one
outside them stops the gateway (exit 2, `config_error`). `lag_s` (optional)
lets the agent say that the end of a window may be incomplete. Ledger and audit
lines name the template and window only, never a parameter value. The site
probe gains `splunk.agent_templates` while a template is marked, and the
agent logs `tool_research_splunk_site_templates` once at start-up while one is
listed ([team tools](team-tools.md#splunk-agent-templates),
[deploy](deploy.md#splunk-agent-site-template)). Without a mark, every listing,
prompt, response and log line is unchanged. The rule is proposed as an
amendment of ADR-0017 (S13) and ADR-0015.

Nothing is removed from the extension surface.

## 2026-12-12 Candidate selection's call may be bounded, off by default

The operational site tunable `ANSWER_SELECT_TIMEOUT_S` (whole seconds, 1 to 299)
bounds an ordinary turn's candidate-selection call: a call still running then is
cancelled and the turn packs the retrieval order, as a failed selection does.
While it is set, a turn whose selection fell back adds `select_fallback` (its
fixed reason label) to the terminal response, and the trace's
`rag.select_reason` is `timeout` for a cut call. A research turn keeping
selection takes the smaller of the key and `RESEARCH_STAGE_BUDGET_S`. A
scheduled-evaluation arm may set it. Unset, every request and response is
unchanged ([deploy](deploy.md#select-timeout),
[selection](agent.md#candidate-selection)).

Nothing is removed from the extension surface.

## 2026-12-12 The answer evaluation may keep rejected citation lines privately, off by default

`python -m mainframe_rag.eval.answers --stream --citation-capture PATH` (single-turn
rows) writes a new private file (mode 0600, outside any git work tree) holding each
answer's raw model text, its supplied excerpts' citation strings and the three
rejection counters, and adds counts of rejected citation lines per class to the
report, summary, `--export` and trend manifest. `python -m
mainframe_rag.eval.citation_classes PATH` prints those counts from the file. Keep the
file with the private report; it never leaves the site. Without the flag every output
is unchanged ([eval](eval.md#citation-capture)).

Nothing is removed from the extension surface.

## 2026-12-12 Answer text: nothing is removed for looking like a citation

The JSON answer (`/v1/answer`, its `answer` field, also in the stream's final
event) and buffered chat now show every line of the model's text outside its own
citation section. A body line that looks like a citation but is not a supplied
one is no longer removed: it is shown and still counted
(`cites_rejected_unmapped` or `cites_rejected_fragment`). Citations,
verification states, abstention and the three counters keep their values; no
field, message, prompt or default changes. The validated `citations` field and
the closing `**Citations:**` list are the only checked part
([citation validation](agent.md#5-citation-validation)). Readers and scripts that
relied on the body holding only supplied citation lines read the closing list
instead.

Nothing is removed from the extension surface.

## 2026-12-12 ZOS_BRIDGE_NODES pins the z/OS bridge to named nodes; the bridge rolls once

A new z/OS read key, `ZOS_BRIDGE_NODES` (`zosRead.nodeNames`, a comma list
of node names, empty by default), gives the bridge pod a required node affinity
on `kubernetes.io/hostname` for exactly those names. It serves topology B of
the [source address](deploy.md#zos-source-address), a proposed amendment of
ADR-0012 that is not in effect until the maintainer accepts it. A name that is
not a `kubernetes.io/hostname` label value is refused with reads on or off.
With every named node drained, tainted or removed, the pod stays Pending and
reads are unavailable until a named node returns or the key changes. Empty, no
affinity renders and the pod is scheduled as before.

With reads on, the bridge pod rolls once on this upgrade, whether the key is set
or not: it gains the `MCP_NODE_IP` variable (the node's address, from
`status.hostIP`), which the bridge's probes print. With reads off nothing about
the bridge renders.

Nothing is removed from the extension surface.

## 2026-12-12 The agent's connection counts now bound the model client and the shared pools

`HTTP_MAX_CONNECTIONS` and `HTTP_MAX_KEEPALIVE_CONNECTIONS` (200 and 100, the
defaults unchanged) now bound the reasoning-model client's pools and the
agent's two shared HTTP pools (the embedder, tokenizer and reranker use the
sync one). Before, those pools ran on the HTTP library's own limits, 100
connections and 20 kept alive, whatever the settings said, so with no key set
the effective caps rise to 200 and 100. The evaluation commands that build the
model client, the scheduled site evaluation among them, take the same counts.
A call past the cap waits for a free connection within its own timeout
([agent](agent.md#6-lifespan-pools-timeouts)). Neither setting is an operator
key; no action is needed. The Qdrant pools are unchanged.

Nothing is removed from the extension surface.

## 2026-12-12 INGEST_DENSE_REUSE=report measures dense reuse, default fresh

A new operational site tunable of the ingest Job, `INGEST_DENSE_REUSE`:
`fresh` (the default, the behaviour before) or `report`. `report` embeds and
stores every chunk exactly as `fresh` does and, in a `--reingest` build
attempt only, also measures what taking the live generation's stored dense
vectors would save and logs it (`dense_reuse`, `dense_reuse_doc`,
`dense_reuse_done`). The key is not part of the manifest, the rules version or
the generation's name, so setting or unsetting it never starts a build.
`reuse` is not in this release: validate refuses it, and the ingest pod given
it directly refuses to start with
`INGEST_DENSE_REUSE=reuse is not available in this release: set fresh or report`
([deploy](deploy.md#dense-reuse), [ingest](ingest.md#dense-reuse)).

Nothing is removed from the extension surface.

## 2026-12-12 Stage counts in answer responses; select_offered with no key set

The terminal response of `/v1/answer` and the chat routes (the JSON body, the
stream's `final` event, the chat finish chunk) gains up to three integer
counts, each only on a turn where its stage ran: `select_offered` (candidates
offered to the selection call, pinned hits excluded), `window_added` (chunks
the reading window appended) and `read_whole_documents` (documents or members
read whole) ([agent](agent.md#1-endpoints)). Candidate selection is on by
default, so with no key set an answer whose selection call was made now
carries `select_offered`; a turn where selection makes no call does not
([selection](agent.md#candidate-selection)). The reading window and whole
reading stay off by default, so their counts appear only when switched on. A
client that rejects unknown response keys must accept these. No key changes.

Nothing is removed from the extension surface.
