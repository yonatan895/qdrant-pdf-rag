# ADR-0009: The air-gapped GitLab is a downstream fork; one pinned dev workspace image

- **Status:** accepted by the maintainer on 2026-11-13. It applies these
  maintainer decisions; the labels are used below:
  - 2026-10-27: **D2**, a Verifier-owned change lands as its own commit;
    **D3**, a separate signed dev kit (§8); **D4**, practically nothing
    leaves the gap, so its GitLab is a downstream fork (this record).
  - 2026-10-27, the open questions: **Q1**, gap code reaches production only
    as a signed gap release (§5); **Q2**, `gap/config/` may hold the site's
    non-secret configuration, never secrets (§3); **Q5**, CODEOWNERS covers
    every path except `gap/`, and the protected list also needs a second
    named approver (§6). Coordinator defaults: **Q3**, the kit key covers
    the dev lock, the Task and Helm pins and the image recipe (§8); **Q4**,
    the dev kit is signed with the connected release key, and the gap
    release key is a separate trust anchor (§5, §8); **Q6**, `GL#NNN` names
    a gap GitLab issue (§7); **Q7**, no gap producer for the verification
    rows GitLab cannot run, for now (§6); **Q8**, the site layer is `gap/`
    (§3); **Q9**, the issue snapshot refreshes with each kit (§7).
  - 2026-10-27: "the air-gapped environment is production"; the namespace
    answer (open question 1, §2); the extension surface is a public API
    (open question 2, §9). 2026-12-03: an accepted ADR may retire an item
    with no successor (§9, Retirement).
  - 2026-10-28 and 29, the F9 + F5 amendment (§2, §3, §8): the bastion
    toolchain, isolation before the fresh install, the operator workstation
    facts, and decisions D-1 to D-10, each stated where it is cited. This
    record writes them D-1 to D-10, apart from the earlier D2 to D4. Its
    review accepted the runner manager as trusted vendor code with the
    production Secrets (replaced on 2026-10-30), and fixed the Windows
    trust anchor and the session-piped bastion registry credential (§8);
  - the CI namespace, agent iteration and coding-model key decisions of
    2026-10-30, which revise D-1, D-4 and D-5 (§2).

  This record replaces the AGENTS.md rule "Keep one public GitHub /
  air-gapped GitLab history"; AGENTS.md already carries the new wording,
  "Air-gapped GitLab is a downstream fork". Accepting it changes no product
  default, identity or baseline. The enforcement and tooling it commits to
  are follow-up items (listed at the end); the section after the
  Decision says which of them exist today. Amended by
  [ADR-0016](0016-argo-cd-pinned-to-signed-release.md) (proposed): in a namespace deployed
  through the platform's Argo CD (the pilot first), the apply is pinned to
  the signed MANIFEST sha and checked after the sync (Decision, §1, §5 steps
  5 to 7); each cluster's bastion moves to a tools namespace (§2, §8); and
  `gap/config/` holds one directory per cluster and namespace, with its
  `airgap.env` and Application manifests (§3, §9). Its Amendments table
  scopes each row.
- **Context:**
  - Releases reach the gap as signed bundles, and practically nothing leaves
    it. A single shared history cannot exist, because commits made in the gap
    never return.
  - The air-gapped environment **is** production. The live service runs in
    a non-production namespace on the site cluster. Dev pods and GitLab
    runners run on the same cluster in a separate CI namespace (§2).
  - Development continues there with less capable models, which have
    first-hand production context but no internet and no GitHub.
  - The gap cannot build a unit-test environment from what is transferred
    today: the bundle has no dev wheels, no Helm and no Python 3.14.
  - Review, acceptance and the Verifier exist only on GitHub.
  - The gap's GitLab supports approval rules, CODEOWNERS and project access
    tokens.
  - The site operator workstation is Windows with no WSL and only `oc`. The
    site registry holds only images that earlier releases brought.
- **Decision:**
  - The air-gapped GitLab is a **downstream fork**. Its `main` is upstream
    release merges plus gap-local commits.
  - Gap work lives in a reserved **site layer** so that every release merges
    cleanly.
  - Gap code reaches production only as a **signed gap release**. Production
    deploys only signed releases, never an unsigned checkout.
  - Development, CI and rehearsal are **isolated from the live release**.
  - GitLab CODEOWNERS and approvals stand in for the Verifier.
  - A separate signed **dev kit** carries one pinned dev workspace image. The
    bastion, the dev pod and the runner jobs run it, each under its own
    identity. The kit is a prerequisite of the fresh install.

## Enforced today and still promised

Checked against this tree when the record was accepted. Labels: **Enforced**
means a runtime guard here refuses the counterexample; **Enforced by test**
means a test here fails on it; **In code** means the mechanism is present and
tested here, not that a site has run it; **Partly** means part of the item
exists here and the rest is a site record; **Not started** means none of it
exists here. "Site record" items cannot be verified from this tree.

| Item | What exists today | Verified by |
|---|---|---|
| F1 | Unverified-checkout refusal: `check_checkout_sha` in `scripts/airgap/common.sh` refuses, outside dry-run, a checkout that is not a verified signed release, except under the documented connected-rehearsal opt-out `AIRGAP_UNVERIFIED_CHECKOUT=1` together with `CI_REHEARSAL=1`. Its callers are `scripts/airgap/validate.sh`, `ingest.sh`, `load.sh`, `deploy.sh` and `retire_legacy.sh`. **Enforced.** | The function and those callers are in the files; `grep -rn check_checkout_sha scripts` finds them. |
| F2 | Origin-bound anchors: `scripts/airgap/bootstrap.sh` reads exactly one `origin:` line and, when an anchor is set, verifies with `SNEAKERNET_TRUSTED_PUB` for upstream or `SNEAKERNET_GAP_TRUSTED_PUB` for gap; without one it is trust-on-first-use for an upstream bundle and refuses an `origin: gap` bundle (F6). **In code.** | The anchor and origin handling is in the file. |
| F3 | `gap/` and `.gitlab/` absent upstream: `tests/test_hygiene.py` fails on GitHub Actions when either path exists. **Enforced by test.** | The test exists. |
| F4 | CODEOWNERS generator: `scripts/gap_codeowners.py`. **In code.** The GitLab-side protection settings are site records, not verifiable here. | The script exists. |
| F5 | Dev kit: the pack, install and `agent_doctor` path. **In code.** | `scripts/devkit/pack.sh`, `scripts/devkit/install.sh` and `scripts/agent_doctor.py` exist. |
| F7 | Import procedure: `scripts/gap/import_release.sh`, exercised on throwaway repositories. **In code.** | The script and `tests/test_gap_import_release.py` exist. |
| F10 | Extension surface: `scripts/extension_surface.py` derives the list; a snapshot and test pin it. **In code.** | The script, `tests/fixtures/extension-surface.json` and `tests/test_extension_surface.py` exist. |
| F8 | Owner-document updates. **Partly:** `docs/deploy.md`, `docs/task-runner.md`, `docs/live-stack.md`, `docs/licensing.md` and `docs/install_and_ops.md` carry gap content; the remaining Consequences entries are not confirmed updated here. | Those files contain the gap sections. |
| F9 | Namespace isolation: the manifests in `deploy/workspace/` and `scripts/devkit/isolation_proof.py` exist. **Partly:** the live proof at a site is not recorded here. | The directory and script exist. |
| F11 | GitLab CI iteration: `.gitlab-ci.yml` shards the unit job (`parallel: 4`), marks every job `interruptible` with automatic cancellation of redundant pipelines, sets the `gate` and `wip` runner tags, and selects lanes on branch pipelines through `scripts/gitlab_lanes.py`; `tests/test_ci_gitlab_parity.py` pins the pipeline shape. **Enforced by test.** Running it on a real site runner is not recorded here. | `grep -n 'F11\|interruptible\|parallel:' .gitlab-ci.yml` finds the markers; the pipeline-shape cases in `tests/test_ci_gitlab_parity.py` and `scripts/gitlab_lanes.py` cover them. |
| F6 | Gap release pipeline (§5). **Partly, in code:** increment 1, `scripts/gap/release.sh` (classify, pack, assemble, verify), `scripts/gap/sign_vault.py`, the `gap_*` MANIFEST checks in `bootstrap.sh` and the shared chain check, the [runbook](../runbooks/gap-release.md) and the [record template](../gap-release-record.md). Also the `sign` workspace role, the rehearsal egress policy, `release.sh rehearse-check` (on the rehearsal workspace's resolved deploy target) and `render-role`, and the bastion-to-Vault isolation probe. Increment 2, `scripts/gap/image_layers.py`: uncompressed replacement of the `src/` and `scripts/` image layers; its registry round trip ran in review with `load.sh`'s skopeo commands; the factory differential and the Kind lane with a visible `src/` change exist as the `kind-gap-rehearsal` lane (`scripts/ci/gap_rehearsal.sh`), non-gating until its first green run on `main`; a green run of it on the commit the release is cut from is required before a gap release that replaces a layer is promoted (maintainer decision, 2026-12-03). Not started: the generated gate table and the §5 D8 guard; no site has run it. Amendment 2026-12-08 (maintainer's decision): the Kind lane with a visible `src/` change is merged as the end-to-end proof of this path; a release driver is not part of F6. | The scripts and `tests/test_gap_release.py`, `tests/test_gap_allowlist.py`, `tests/test_gap_image_layers.py`, `tests/test_gap_sign_vault.py` exist. |

A gap release can carry a `src/` or image-bound `scripts/` change through
layer replacement (increment 2). The maintainer raised F6 in priority on
2026-11-13.

## Delivery decisions of 2026-12-08

The maintainer decided on 2026-12-08:

1. A release is a signed commit on a named runtime image, and upstream and
   gap releases use one path.
2. Upstream CI assembles its app images with `scripts/gap/image_layers.py`.
3. The agent and ingest roles share one app image.
4. The signature moves to one statement file.
5. One release may change image bytes with no source change so that the app
   images get smaller: the wheels are mounted for the install step and the
   image holds no copy of them. A repeatable runtime build is not part of
   this decision.
6. The rehearsal rule in §5 below.
7. The release driver is not made a permanent part.
8. ADR-0016 and a separate deployer stay off the delivery path.
9. The dev kit becomes a runtime image under the same statement.
10. No hot-loaded prompts or rule data, and no signed evidence channel.

Sections 1, 5 and 8 below describe what is in code. Each is amended in the
change that implements the decision, and until then the accepted text is the
rule. The sentences below that carry an amendment dated 2026-12-08 are the
exception: they apply from the acceptance of this section.

## 1. One-way flow and release trust

- **Release sources.** Upstream (GitHub `main`) is the only source of
  upstream release commits. They enter the gap only as the signed bundle that
  the [release gate](../release-verification.md) accepted, and the bundle's
  `repo.bundle` HEAD is the release commit. A **gap release** (§5) is the
  only other source of production code.
- **Current behavior** (F1 and F2 are done) of `check_checkout_sha` in
  `scripts/airgap/common.sh`, which load, deploy, ingest and validate call
  (the pipeline runs all four), and so does `retire_legacy.sh`, the other
  writer-key entry point:
  - Outside dry-run it refuses, with a fixed message, any checkout that is
    not a verified signed release as the decision below defines it. No
    MANIFEST, no configured trust anchor, a signature that does not verify
    against the anchor, HEAD other than the MANIFEST sha, and a tracked or
    hidden change are each refused.
  - The signed MANIFEST declares its origin in one line, `origin: upstream`
    or `origin: gap` (F2). The guard verifies the signature with the anchor
    for that origin only: `SNEAKERNET_TRUSTED_PUB` for upstream (required for
    an upstream bundle) and `SNEAKERNET_GAP_TRUSTED_PUB` for gap. A missing,
    repeated or unknown origin, a signer that is not that origin's anchor, two
    anchors holding the same key, and an anchor that is a link or lies inside
    the checkout or the bundle are each refused. The import (§4) accepts only
    `origin: upstream`.
  - Under `AIRGAP_DRYRUN=1` it still prints `Notice: dry-run — checkout not
    release-verified` and returns 0.
  - So a plain clone of the fork runs nothing live in the gap.
- **Decision (follow-up F1):** outside dry-run, load, deploy, ingest and
  validate refuse, with a fixed message, any checkout that is not a verified
  signed release. A verified signed release means three things:
  - the MANIFEST's `SHA256SUMS` signature verifies against a configured
    trust anchor, either the upstream release key or the gap release key;
  - HEAD equals the MANIFEST sha;
  - there is no tracked or hidden change.
- **The dev-only opt-out** is one explicit variable,
  `AIRGAP_UNVERIFIED_CHECKOUT=1`, read from the process environment only
  (never `airgap.env`). It keeps the pre-F1 rules: no MANIFEST runs with a
  notice, and without an anchor the signature check is trust on first use.
  It is accepted only together with the existing `CI_REHEARSAL=1` marker,
  which already means "only in a disposable lab, never in the air gap". It
  is refused with a fixed message otherwise. Only connected-side developers and
  the connected CI and Kind lanes may use it. Nobody in the gap uses it, and
  gap rehearsals use signed gap releases instead (§5).
- **Credentials.** The dev pod and the runner jobs run in the CI namespace
  with no RBAC, and job code never sees the runner manager's credentials
  (§2). The dev pod's LiteLLM key is its own, never a production serving
  key. The bastion holds the operator's session token and the registry
  robot auth, memory-only and for one session (§8). So even an unverified
  checkout in the gap cannot change the live release.
- **Outbound.** Nothing in this ADR moves code out of the gap. An upstream
  defect found there leaves only as the organisation permits, at most as a
  description without site data.

## 2. Isolation of development from the live release

- **Namespaces (open question 1, answered; CI namespace decided
  2026-10-30).** Two namespaces share the site cluster:
  - The **production namespace** holds the live release and the bastion.
    Today it is non-production. Once it has been stable for a period, the
    service moves to the production cluster with a production IdP client.
    The move is a planned fresh install, not an in-place upgrade: the
    identical signed release is promoted there (§5 step 6) with a new IdP
    client. After the move, the old namespace stays as the gap-release
    rehearsal namespace.
  - The **CI namespace** holds the GitLab runner manager, its job pods and
    the dev pod. The platform team creates it. Nothing in it holds
    production deploy authority, and the gap release signing key and any
    image push credential never enter it: the runner manager can read every
    Secret there and exec into every pod. F6 has no build or sign job: the
    gap pack runs in the bastion and signing happens outside it (§5).
  - The namespace in use on 2026-10-28 is torn down, not remediated. The
    fresh install starts with every rule below in place, so F9 and F5 land
    before it.
- **Identities (F9).** Each pod role has its own ServiceAccount. The
  **F9-defined pods** (bastion, dev and runner job) have no RBAC and no
  token automount, and their egress is limited to the listed destinations.
  Their manifests and the contract the isolation proof reads are in
  [`deploy/workspace/`](../../deploy/workspace/contract.json):

  | Role | Namespace | ServiceAccount | Egress |
  |---|---|---|---|
  | bastion | production | its own; acts with the operator's session credentials (§8) | `kubernetes.default.svc` at the API server addresses in site config (D-3), site registry, GitLab read-only, to fetch the F6 release tag, DNS |
  | dev | CI | its own | GitLab, the LiteLLM endpoint (with the dev key, below), DNS |
  | runner job | CI | `mfr-runner-job` | GitLab, DNS |
  | runner manager | CI | created by the site's GitLab Runner Operator | `kubernetes.default.svc` at the API server addresses in site config, GitLab, DNS |

  No F6 step runs as `mfr-runner-job`: the gap pack and verify run in the
  bastion, and the signature is made outside the bastion (§5).
- **Labels.** F9-defined pods carry only the
  `workspace.mainframe-rag.io/role` key (`bastion`, `dev`, `runner`), never
  `app` or `app.kubernetes.io/*`. Chart NetworkPolicies, Services and the
  vendored Qdrant chart select on those keys, so such a label could admit a
  workspace pod to production peers or make it a Service backend.
- **Egress-side enforcement.** Each F9-defined pod in the production
  namespace is selected by a default-deny policy plus its egress
  allow-list. In the CI namespace, one default-deny egress policy selects
  every pod (`podSelector: {}`), the runner manager included, and each role
  gets its allow-list from the table. Production Qdrant has no
  NetworkPolicy, so this egress policy is what keeps CI pods off it (its
  API keys still guard the data). The agent is also guarded on the ingress
  side: the chart's agent policy admits only pods of its own namespace,
  unless `networkPolicy.allowedNamespaces` lists another. The site config
  never lists the CI namespace there.
- **Production authority.** Of the F9-defined pods, only the bastion
  reaches the API server and the registry. Operator scripts reach the
  service through `$KC exec`, so the bastion needs nothing else to deploy.
  Dev and runner-job pods have no route to either, so the network enforces "only the
  bastion holds production authority". No F9-defined pod can read a
  production Secret (the Qdrant writer and admin keys, the gateway keys,
  the OIDC client secret) or write any production workload object. The gap
  signing key is not a production Secret at all (§5).
- **Runner manager (D-1, revised 2026-10-30).** CI runs in the CI namespace
  through the site's GitLab Runner Operator, with the Kubernetes executor.
  Each job runs in a fresh pod under `mfr-runner-job`; GitLab `services:`,
  such as the `sim` Qdrant, run as containers inside it. Job code never sees
  the manager's credentials.
  - The manager's operator-created Role lets it read every Secret in the CI
    namespace, create and delete pods there, and exec into or attach to
    them. A Role cannot narrow these to names generated at run time.
  - The namespace boundary confines it. The manager can read the CI
    namespace's Secrets (the runner token, `mfr-dev-gitlab`,
    `mfr-dev-litellm` and the pull-only registry robot), never a production
    Secret. This replaces the 2026-10-28 acceptance of the manager as
    trusted vendor code with production Secrets, and the request for a platform
    ValidatingAdmissionPolicy is withdrawn.
  - The runner configuration allows no job overrides. It has no
    `*_overwrite_allowed` setting (ServiceAccount, namespace, annotations,
    helper image), restricts `allowed_images` and `allowed_services` to the
    site registry, runs no privileged container, and sets requests and
    limits on every container (build, helper and services).
- **CI capacity and agent iteration (2026-10-30).** Gap agents reach the CI
  namespace only through GitLab: they push a branch and read the result (on the
  agents VM, through its GitLab broker; see "Agents VM" under Secrets).
  The maintainer states (2026-11-13) that at the site coding agents run in the
  dev pod in the CI namespace and also on a separate agents machine outside
  OpenShift ([agents VM](../agents-vm.md)); the recorded site proofs for that
  machine are still listed as not run in that document. The machine is an
  addition, not a replacement.
  The dev pod has no RBAC there, because creating a pod would let it mount
  any Secret in the namespace.
  - There are four job slots of about 1 CPU each, since pytest runs on one
    core. They form two runner registrations: `gate`, one slot for ready
    merge request and tag pipelines, and `wip`, three slots for branch and
    draft merge request pipelines, a draft read from its title (GitLab 17.0
    or later). A draft still runs every lane.
    Agent work never queues ahead of a merge gate. Tag pipelines on `gate`
    run only the verification lanes; F6 has no build or sign job on any
    runner (§5).
  - The unit job is sharded (`parallel: 4`). Jobs are `interruptible`, and
    redundant pipelines are cancelled automatically, so only a branch's
    newest commit holds slots.
  - Branch pipelines select lanes with the fail-closed classifier in
    `scripts/review_tooling.py`, as GitHub does. Merge request and tag
    pipelines still run every lane.
  - `scripts/gap/ci_status.py` (standard library, `read_api`) waits on a
    commit's pipeline and prints each job's status and the failing test ids
    from its JUnit report.
- **Secrets.** No F9-defined pod in the production namespace mounts a
  Secret; the bastion's credentials are session-piped (§8). In the CI
  namespace the dev pod mounts two:
  - `mfr-dev-gitlab` (D-4, amended 2026-10-30), a GitLab project access
    token. It is a bot identity with the Developer role, so it cannot
    approve, merge to protected `main` or change approval rules. Its scopes
    are `read_repository`, `write_repository` and `read_api`, never `api`.
    `read_api` reads pipelines, job logs and test reports. The token expires
    after about 90 days and is rotated.
  - `mfr-dev-litellm`, the coding agents' own LiteLLM key (below).

  **Agents VM (amended 2026-12-04).** The [agents VM](../agents-vm/gitlab-broker.md#gitlab-broker)
  holds a project access token of the same kind: bot user, Developer role, scopes
  `read_repository`, `write_repository` and `read_api`, never `api`. It is held by
  the broker container `mfr-gitlab-broker` alone, never by the container where agent
  code runs, because that code can read any file there. Agents push `agents/<name>`
  branches, fast-forward only, and open draft merge requests through push options the
  broker builds from a fixed table; they never approve, merge or mark ready. The
  `wip` pipeline at the head sha is the recheck, and only a person marks a draft
  ready. Agent-authored CI configuration and tests then reach the `wip` runners with
  no person in the loop, so the isolation proof below must hold before agent pushes
  are relied on. If push options do not create the draft at the site, agents push
  only and a person opens the merge request.

  The runner manager holds the operator's runner token Secret. Job pods
  pull with a pull-only registry robot in the CI namespace, never the
  production push robot.
  Pull credentials are `imagePullSecrets`: kubelet credentials the
  containers never see, not Secret mounts. The bastion names the existing
  production pull robot; the dev pod and job pods name the CI pull-only
  robot. A `<serviceaccount>-dockercfg-<suffix>` Secret that OpenShift
  injects is allowed there too, never as a mount. The platform team is asked whether etcd encryption
  at rest is enabled.
- **The coding model's key (maintainer decision 2026-10-30).** The gap's
  coding agents call the product's LiteLLM endpoint with their **own key**,
  which the platform team issues separately from the product's serving keys.
  It lives in `mfr-dev-litellm` in the CI namespace, and the dev pod's egress
  allows the LiteLLM endpoint. The dev key has its own rate limit, budget,
  attribution in LiteLLM logs and spend, and rotation, so a runaway agent
  loop or a leak from the dev pod never touches production serving. The
  runner manager can read it, like every CI namespace Secret, and runner
  jobs never receive it.
- **Resources (D-5, revised 2026-10-30).** Both namespaces enforce quota on
  requests and limits, so every workspace container sets both, with small
  caps.
  - The production request covers production at site sizing (set as site
    `QDRANT_*`/`INGEST_*` values at the fresh install), the bastion and
    rollout surge.
  - The CI request covers the manager, the four job slots and the dev pod
    with its PVC (§8). Its figures are a draft estimate, still to be
    measured on the real jobs.
  - Both sets of figures are recorded privately. CI no longer shares a
    quota with production, so the rule that runner jobs never run alongside
    an ingest Job is retired.
- **The isolation proof** (`scripts/devkit/isolation_proof.py`, recorded in
  `gap/records/`) covers both namespaces. It holds:
  - each ServiceAccount's `can-i` list, as verbs and resources only,
    including the manager Role's verbs and resources;
  - a negative matrix of what each identity is refused;
  - every pod classified by its labels, with mounted Secrets checked
    against the allowed list above: none on F9-defined pods in the
    production namespace; in the CI namespace, the dev pod's two, the
    manager's runner token and the pull robot;
  - the rendered runner configuration, showing that it allows no override;
  - live network probes from each F9-defined role and from a probe pod
    carrying the runner manager's labels, including the API server addresses
    (D-3), probes from the CI namespace to production Qdrant and the agent,
    and a negative control that shows the probe reaches a target once the
    policy is absent;
  - the production release's `networkPolicy.allowedNamespaces`, showing it
    does not list the CI namespace.
- **Test data.** Tests and development never write to the production
  collection or alias. The dev pod's Qdrant is a localhost sidecar, and a CI
  job's is the `sim` service inside its job pod. Rehearsals use a
  non-production release with its own PVCs (§5). The chart fixes the logical
  collection name, so a separate collection in the production Qdrant is not
  an option without its own approved concern.
- **Storage.** The import procedure (§4) needs room for about three times
  the release tarball, on the dev PVC (§8). Remove `$R` after the import MR
  merges.

## 3. Site layer

`site/` is taken: it is the public static website. The site layer is:

| Path | Holds |
|---|---|
| `gap/README.md` | The gap entry point, read after AGENTS.md. It names the gap maintainer group and the named approvers, restates these rules and says where site inputs live. Never name it `AGENTS.md`: the context check would require it in the upstream chain table |
| `gap/patches.md` | The gap-patch ledger. A `# Gap patches` title line, then one section per patch: a heading `## GL#NNN <full commit sha>`, then one `- path: <path>` line per upstream-owned path the patch changes. A line looks like a heading when a `#` comes before its first ASCII letter or digit, read as bytes; it must be exactly such a heading, or the title on line 1 (`# ` and no other `#`). The import and the gap release proof apply this one rule and refuse any other, such as `##GL#`, ` ## `, `##<tab>`, `###`, `# GL#NNN <sha>` or a non-breaking space or control byte before `##`. A `- path:` line before the first heading is refused too. Other lines are free text. Sections are in application order: a new patch is appended at the end |
| `gap/config/` | The site's non-secret configuration (Q2), such as its `airgap.env` without secret values. Secrets stay in Kubernetes Secrets or the site's secret store and are referenced by name only. Site values for the `deploy/workspace/` manifests go in `gap/config/workspace.env`. Rehearsal-only overrides (`CI_REHEARSAL` keys) never go here |
| `gap/records/` | Dated site records, `YYYY-MM-DD-<slug>.md`: imports, gap releases, go-live checks, isolation proofs, incidents. Gap records never go in `docs/records/` |
| `gap/runbooks/` | Site procedures that upstream cannot know |
| `gap/dev/` | Site dev notes. The workspace manifests are upstream-owned (below) |
| `.gitlab/CODEOWNERS` | Generated (§6). GitHub ignores `.gitlab/` |
| `.gitlab/issue_templates/`, `.gitlab/merge_request_templates/` | Gap issue and MR forms |

Everything else is **upstream-owned**: `AGENTS.md`, `docs/` (including the
ADRs and `docs/records/`), `.agents/`, `.claude/`, `.github/`,
`.gitlab-ci.yml`, `airgap.env.example`, `charts/`, `deploy/`, `images/`,
`scripts/`, `src/`, `tests/`, `evals/`, `Taskfile.yml`, `taskfiles/`, the
locks and pins, and `site/`. The workspace manifests live in
`deploy/workspace/`, not `gap/`: upstream never tracks `gap/`, and the fresh
install needs them on day one.

- **Upstream never tracks `gap/` or `.gitlab/`.** F3 lands with this
  record: a check in `tests/test_hygiene.py` fails on GitHub Actions
  (`GITHUB_ACTIONS=true`) when either path exists. It asserts nothing
  elsewhere, because the fork does track those paths and never runs GitHub
  Actions. Step 3 of the import also refuses a release that tracks them.
- **Hard boundaries.** Apart from Q2, the site layer obeys every AGENTS.md
  hard boundary: no secrets, tokens, kubeconfigs, manual text, corpora,
  vectors or snapshots.
- **A gap patch** is one gap commit that changes upstream-owned paths. It
  needs an approved GitLab issue and carries a `Gap-Patch: GL#NNN` trailer.
  Its ledger section lands in the same MR. A Verifier-owned path takes its
  own commit, as on GitHub (D2). A gap patch reaches production only inside
  a signed gap release (§5).

## 4. Release import procedure

The procedure is [`scripts/gap/import_release.sh`](../../scripts/gap/import_release.sh)
(follow-up F7); `sh scripts/gap/import_release.sh --help` prints its usage,
and `tests/test_gap_import_release.py` runs it on throwaway repositories.
This section keeps the decision and the stop semantics.

The gap maintainer creates the fork once:
1. Verify the first upstream release: check the tarball's `.sha256`,
   unpack it, and run its `sh bootstrap.sh` with `SNEAKERNET_TRUSTED_PUB`
   set. Bootstrap checks the signature against the anchor, every member
   checksum and `repo.bundle` HEAD against the MANIFEST sha. No fork
   checkout exists yet, so this runs the bundle's own code; every later
   import verifies with the fork's code first (step 1 below).
2. Push its history to the empty GitLab project.
3. Commit `gap/README.md`, a `gap/patches.md` that holds only its title
   line and the `.gitlab/CODEOWNERS` that
   `python3 -I scripts/gap_codeowners.py write --group @<group> --approver @<user>`
   writes (§6), with the trailer `Upstream-Release: <SHA>`.
4. Then protect `main` (§6).

Agents never push `main`.

**Every later import.** Export the five inputs, then run the script from
the fork clone:

```sh
export SHA=<40-hex sha from the tarball name qdrant-pdf-rag-<SHA>.tar>
export BUNDLE=/abs/path/qdrant-pdf-rag-$SHA.tar
export SNEAKERNET_TRUSTED_PUB=/abs/path/trusted-release-signing.pub
export FORK=/abs/path/gitlab-clone
export R=/abs/path/releases/$SHA
sh "$FORK/scripts/gap/import_release.sh"
```

The script runs these steps. Each refusal is a fixed `STOP:` line in it.

0. **Reset.** It is safe on every run and is how to resume after any stop.
   It never discards work that exists nowhere else. Every stop check runs
   first and changes nothing: a pushed branch, commits after `IMPORT READY`,
   an untracked file, a rebase or `git am` in progress, a name clash for a
   kept branch, a detached `HEAD` on a commit no branch, tag or remote branch
   contains (keep it with `git branch <name> HEAD`), and any local change or operation in progress outside the
   unfinished import (on another branch, say). Only then does it set
   aside the unfinished import's uncommitted tracked changes with
   `git stash push -m "import_release <SHA> <UTC timestamp>"`, print that
   name and the `git stash apply` command for that stash (nothing when the
   changes match `HEAD` and no stash is made), abort that
   import's merge, revert or cherry-pick, and remove `$R`. The local
   `import/<SHA>` branch is deleted only when its tip is the script's own
   work: already on `origin/main`, or set by the script's last step (its
   reflog entries carry the reflog action `import_release <SHA>`). Commits
   anyone else added are kept: the branch is renamed
   `import/<SHA>-<UTC timestamp>` and the name is printed. Keeping, rather
   than stopping, lets a crashed or stopped run resume with no operator
   step and still loses nothing; the operator deletes the kept branch once
   its commits are moved or not needed.
1. **Verify the bundle** with the fork's own code: the `SHA256SUMS`
   signature against the trust anchor, every member checksum, and
   `repo.bundle` HEAD equal to the MANIFEST sha. The trust anchor is
   required; there is no trust on first use. Only an upstream release is
   imported: the MANIFEST must say `origin: upstream` and verify with the
   upstream anchor (F2). A gap anchor that is set stays set, so the live
   guard's anchor rules apply here too: two anchors holding one key, or a gap
   anchor that is a link or not a readable file, stop this step. The signature covers only the
   listed members, so the tarball may hold nothing else: a link, a path, a
   repeated name or an unlisted member stops the import before that member
   is unpacked. The bundle unpacks into `$R/bundle`, never over a file the
   script writes. Then the verified bundle's `bootstrap.sh` runs into
   `$R/bundle/release`.
2. **Find the last import** from the newest `Upstream-Release:` trailer on
   `origin/main`.
3. **Refuse** a release that is already imported or older, one that does
   not descend from the last import, and one that tracks `gap/` or
   `.gitlab/`. Then branch `import/<SHA>` from `origin/main`.
4. **Set aside** every ledgered gap patch: revert them newest first (the
   ledger lists them in application order), then empty the ledger.
5. **Merge** with a merge commit that carries `Upstream-Release: <SHA>`.
   With every gap patch set aside, any conflict is unexpected and stops the
   import.
6. **Re-apply** every patch in ledger order. One that conflicts or is now
   empty stays set aside: its ledger section is dropped, and
   `$R/issue-notes.txt` holds the note for its GL# issue (below). When the
   release made a re-applied patch's change on one of its paths, its section
   drops that `- path:` line and the note names the path; no MR on `main`
   is needed, and the merged ledger still passes the gap release proof.
7. **Prove the upstream tree:** outside the site layer the fork equals the
   release except exactly the paths the ledger lists, and by content it
   equals the release with each ledgered patch replayed in ledger order (the
   same rules as the gap release proof, `verify_ledger_proof` in
   `scripts/gap/release.py`). An unledgered change on a ledgered path stops
   here, naming the path, unless step 4's revert already took it away (a
   change that undoes part of a ledgered patch). Step 3 also refuses a
   ledgered merge commit. Then it writes
   `$R/env-keys.diff` and `$R/release-notes.diff`.

- **Success:** it ends with `IMPORT READY <SHA>` and prints the push
  command. It never pushes.
- **Failure:** any failure, including one with no STOP line of its own,
  ends with one `STOP:` line that names the cause and the next action. When
  the action is a report, open or update a GitLab issue titled
  `Release import <SHA> stopped`, with the last 20 lines of output.
- **Rerun:** after any stop, rerun the same command. Step 0 resets, and the
  run ends as an uninterrupted run would. After success, a rerun changes
  nothing. Commits added to `import/<SHA>` after `IMPORT READY` stop a
  rerun; they are never deleted. Commits added to an unfinished import are
  kept as the printed `import/<SHA>-<UTC timestamp>` branch, and its
  uncommitted changes as the printed stash. An untracked file stops step 0
  until the operator commits or removes it.
- **Never** rerun after the branch has been pushed; the script refuses.
  Fix forward with new commits on the MR branch instead. Never use
  `git rebase`, `--force`, `-X ours`, `-X theirs` or `--squash`, and never
  edit an upstream-owned path to make a check pass.

After `IMPORT READY`:

1. Run these by hand.
   - **Dev kit.** If `agent_doctor` refuses the dev kit, it names the kit to
     request. Stop until that kit is installed.
   - **CODEOWNERS.** The `hygiene` job fails while the file is stale. Run
     `python3 -I scripts/gap_codeowners.py refresh` and commit its output.
   - **Keys.** `$R/env-keys.diff` lists the key changes. Apply them to
     `gap/config/` in their own commit.
   - **Extension surface.** `$R/release-notes.diff` lists each removed or
     renamed name and its migration (§9). Update every gap-owned use of it.
   - **Set-aside patches.** For each line of `$R/issue-notes.txt` (the
     `set-aside` lines of `$R/reapplied.txt`), reopen or comment on that
     GitLab issue with its note: "not re-applied on upstream release <SHA>;
     rework or retire". A rework is a new gap patch. A note that the release
     made the patch's change to a path is a comment only.
   - **Job services.** When the release adds or changes a job service image
     (a `services` reference in `.gitlab-ci.yml` differs from the previous
     release's), do its mirror step in
     [deploy](../deploy.md#quay-image-roles) before the push: its
     `images.txt` digest is under the CI registry path by a
     registry-to-registry copy that preserves it, the CI pull-only robot can
     read it, and the runner's `allowed_services` covers it. Without that
     digest under the CI path the job that names the service cannot start
     it, so every merge-request and tag pipeline fails and nothing can
     merge: do not push the import branch until the `skopeo inspect` proof
     of that step passes.
2. Push the branch with the command the script printed
   (`git -C "$FORK" push origin "import/$SHA"`).
   Let the branch pipeline of that push finish before step 3. No merge
   request is open yet, so it runs on `wip`, never on the `gate` slot, and
   an import that changes `.gitlab-ci.yml` selects every lane. Go on only
   when every job is green there, `load` and `agent-probes` included: both
   gate from the first import. Write the two jobs' durations from that
   pipeline in the release record. If a job cannot be made green, hold the
   import and describe the failure upstream as far as the organisation
   permits (at most a description without site data), for a release without
   that job (the job, its lane map row and their pins together); never
   remove or soften the job in the gap. After the import merges, a pipeline
   that must run `load` on a branch that predates it (every merge-request
   and tag pipeline, and a branch pipeline whose selection includes the
   lane) is read by `ci_status` as FAILED (`expected job load did not
   run`) until the branch takes the new `main`.
3. Open a draft MR named `Import upstream release <SHA>`. Its body gives
   `SHA`, `PREV`, `$R/reapplied.txt` and the follow-up commits.
4. Ordinary approvals and the second approver (§6) apply. The gap maintainer
   merges it with a merge commit. A squashed or rebased import loses
   upstream ancestry and makes every later import conflict.

## 5. Gap releases

Gap-developed code reaches production only as a signed gap release
(follow-up F6; its design and decisions were approved on 2026-11-21). In
this section, and as "§5 D<n>" elsewhere, D1 to D12 name those
decisions, each stated where it is cited, and D9, D11 and D12 at the end of
this section. AGENTS.md "No builds in the gap without an approved issue"
stays, and it is the gate. The procedure, commands and refusals are in the
[gap release runbook](../runbooks/gap-release.md).

1. **Authorise.** An approved GitLab issue names the fork commit to
   release. The gap maintainer creates a protected annotated tag on it, a
   merge commit on the first-parent chain of `main`, with one
   `Gap-Release: GL#<n>` line. No pipeline builds or signs: the tag
   pipeline's status is recorded, and the authorisation is the signer who
   reads the printed commit and release identity and signs (D4).
2. **No build step (D1, D2).** A gap release reuses every image layer of its
   base upstream release byte for byte; only the two layers that hold
   `src/` and `scripts/` may be replaced, written uncompressed from the
   tagged commit's git objects by `scripts/gap/image_layers.py`, and only
   after it rebuilds the base release's two layers from the base commit at
   `diff_id` level. When the tagged trees equal the base's, the base
   archives are reused byte for byte and that self-check does not run
   (maintainer decision, 2026-12-03: no new bytes are produced; every
   release that replaces a layer still runs it first).
   Nothing is executed, downloaded or pushed. The cumulative delta from the
   base release must stay inside the allow-list of
   `scripts/gap/allowlist.py`; a lock, pin, Containerfile, licence input or
   any path not shown safe is refused and goes upstream. The same holds
   for a nested `charts/mainframe-rag/charts/` subtree and any
   `Chart.lock`, and for the licence-tracked vendored assets under
   `src/mainframe_rag/webui/static/vendor/` (their licence record and
   notices are copied from the base).
3. **Pack and sign.** `scripts/gap/release.sh pack` runs in the bastion from
   the installed signed release, in a session without cluster or registry
   credentials. The bundle has the upstream layout, so the same bootstrap,
   load and deploy path runs it:
   - members copied from the verified base bundle (third-party images, Task,
     reference docs (D7), notices), `repo.bundle` holding exactly the
     tagged history (D10), `bootstrap.sh` from the commit, and the app
     archives: the base's under the new sha's names, or with the replaced
     layers;
   - `MANIFEST.txt` with `origin: gap` and `gap_base`, `gap_issue`,
     `gap_tag`, `gap_tree`; `PACKING_RECORD.txt` and `sbom.json` dated by the
     commit;
   - `SHA256SUMS`, whose sha256 is the **release identity**, and its
     signature. Each member is written once and checked by its rule, so a
     rerun converges and a tag has one signed identity.

   The **gap release key** signs it, outside the bastion (D3):
   - Preferred: an RSA-3072 key created in, and never leaving, the site
     Vault; the maintainer's own Vault login signs the prehashed digest with
     PKCS#1 v1.5 and SHA-256 from the workstation. Fallback where Vault is
     not available: a passphrase-encrypted RSA-3072 key from the site secret
     store, used in a zero-egress signing pod that is deleted afterwards
     (every namespace admin can reach that pod while it runs).
   - The bastion never holds a private key, a passphrase or a signing
     credential, and has no sign step. It is a separate trust anchor.
   - Its public key reaches operators inside the site, and its fingerprint
     is recorded in `gap/records/` and carried outside the bastion. The
     anchor operators use is a file outside the fork, `/work/anchors/gap.pub`
     on the bastion (`SNEAKERNET_GAP_TRUSTED_PUB`): the guard refuses an
     anchor inside the executing checkout, so a gap MR can never change it.
4. **Verify and record.** `release.sh verify`, from the installed release,
   checks the signature with the gap anchor, `repo.bundle` by content, the
   base bundle with the upstream anchor, the allow-list and ledger, and
   every member by its rule, before anything from the bundle runs.
   Bootstrap refuses `origin: gap` without the gap anchor. A release record
   from [the gap template](../gap-release-record.md) goes in
   `gap/records/`. Each check is `PASS`, `INHERITED`, `WAIVED`, `NOT RUN`
   or `FAIL`; a NOT RUN required check blocks promotion, as AGENTS.md
   requires (D5).
5. **Rehearse.** Bootstrap the tarball into a fresh workspace and deploy it
   to a dedicated rehearsal namespace, never the production namespace or a
   second release in it (D6: the application release and object names are
   fixed), with its own Qdrant instance and PVCs and never the production
   collection or alias. Pass the
   [go-live checks](../install_and_ops.md#site-openshift-acceptance) there,
   record them, and empty the namespace afterwards.
6. **Promote.** Deploy the identical rehearsed release (the same release
   identity, no repack) from a fresh operator workspace to the production
   release. It is verified against the gap anchor.
7. **Roll back** to the previous signed release, upstream or gap. Deploy it
   from its own retained bootstrap workspace and bundle, as the
   [bootstrap guide](../install_and_ops.md) requires. Data follows the
   [upgrade and recovery runbook](../install_and_ops.md#upgrade-and-recovery-runbook).
   Keep the previous release's tarball and workspace, and the base bundle of
   each kept gap release, until the new one has passed its go-live checks.

An upstream release may take the same rehearse-then-promote path.
Amendment 2026-12-08 (maintainer's decision): an upstream release takes that
path when its runtime (base image pin, lock files, Containerfile, wheels or
BM25 weights) differs from the installed release's or when it needs a
re-embed. Other upstream releases may go straight to the production release.
Until the release statement names the runtime, the notes that accompany the
release state which case applies, as they already state whether it keeps the
installed representation
([upgrade without re-ingest](../install_and_ops.md#upgrade-without-reingest)).
The first release whose app images mount the wheels instead of carrying them
changes the Containerfile, so it takes the path. Later
upstream imports merge into a fork `main` that contains gap releases. Their
gap patches stay ledgered. While the installed release is a gap release, an
upstream release is promoted only if each ledgered patch is contained in it
or released as dropped by `GL#` in the record (D8; a record row until the
mechanical check lands, which it must before the first such import).

D9: a mechanical rehearsal-before-promotion check is deferred; the release
record shows the rehearsal, and a signed promotion attestation may follow.
Amendment 2026-12-08 (maintainer's decision): no release driver and no
separate deployer is added to this path to supply that check (decisions 7
and 8 above). The check stays deferred until the change that implements
decision 6 amends this paragraph.
D11: this section's wording follows the decided path: no pipeline job builds
or signs, and signing happens outside the bastion. D12: increment 1 (trust
path, allow-list, classify, pack and verify, signing and rehearsal support)
and increment 2 (layer replacement) ship as separate reviews in one upstream
release.

## 6. Governance in the gap

- **Settings.** The gap maintainer records these once in `gap/records/`:
  - `main` is protected, with no direct push;
  - a merge needs a successful pipeline and the approvals below;
  - the merge method is a merge commit, and squashing is not allowed.
- **CODEOWNERS (Q5).** A generator (follow-up F4,
  `scripts/gap_codeowners.py`) writes `.gitlab/CODEOWNERS`. It takes the
  owner group and the named approvers as arguments, so no site name enters
  upstream.
  - **Every path except `gap/`** is owned by the gap maintainer group, and
    code-owner approval is required on `main`. The site's GitLab floor is
    17.0, which has no `!` exclusion (17.10), so the section lists each
    tracked top-level entry except `gap/` (plus `.gitlab/`). A new top-level
    path changes the output, so it waits for a regenerated, protected file.
    The file uses only 17.0 syntax: sections and path entries.
  - **The protected list** also needs a **second named approver**. It is the
    list that `scripts/acceptance.py` and `scripts/unit_evidence.py` already
    define (`VERIFICATION_INPUTS`, `taskfiles/*.yml` and the producer
    workflows), plus the gap's own gates: `.gitlab-ci.yml`,
    `.gitlab/CODEOWNERS`, `scripts/check_junit_clean.py`,
    `scripts/gate_l1.py`, the dev kit pin, and the gap release pipeline and
    signing files (both `pack.sh` signers and the F6 gap release tools), the
    generator itself, and `CODEOWNERS` and `docs/CODEOWNERS`, which GitLab
    reads before `.gitlab/CODEOWNERS`. Each approver is a single user, never
    a group; one person may give both approvals (maintainer, 2026-10-31).
  - **The signers' dependencies** are on the list too (maintainer,
    2026-11-02). The entry points that pack, sign or verify a release or a
    kit are `scripts/airgap/pack.sh`, `bootstrap.sh` and `load.sh`,
    `scripts/devkit/pack.sh` and `install.sh`,
    `scripts/gap/import_release.sh`, and the F6 `scripts/gap/release.sh` and
    `scripts/gap/sign_vault.py`. The release guard and its anchor
    checks live in the `common.sh` they source. Every tracked file these
    run or read by name is protected: sourced files, invoked scripts,
    Python imports, pins and the files packed into the kit. The generator
    holds this list as data (`SIGNING_CLOSURE`).
    `tests/helpers_signing_closure.py` derives it from the scripts, and an
    upstream test pins the two equal. A new dependency fails that test
    until the generator lists it. The derivation fails closed: a reference
    it cannot resolve fails unless it is reviewed by name with its reason.
    It does not see paths built at run time (loop variables, string
    formatting), files read through a directory, the text `eval` runs, or
    code loaded from outside the repository.
  - **No standard-library shadow runs in a signer or verifier.** Every
    host-side Python call the entry points reach runs as `python3 -I`, and
    the scripts that import a sibling append their own directory. The
    standard library therefore resolves first, so a file a group-only change
    adds (`scripts/argparse.py`, a sourceless `.pyc`) cannot replace a
    standard module. This rests on the protected scripts, not on the fork's
    `test` job. The derivation fails closed on a reached call without `-I`
    and on a repository `.py` run through its `#!` line, so the upstream
    test pins the property; it also fails on a `sys.path.insert` in
    reached Python. It counts every form the import system loads:
    source, sourceless `.pyc`, extension modules, package `__init__`
    and `__pycache__` bytecode.
  - **No repository-module shadow either** (maintainer,
    2026-11-14). Two more cases bypass `-I`: a file that loads in
    place of a repository module a protected script imports, and compiled
    code, which loads without its source. Both are closed by the protected
    check, not by the `test` job:
    - The generated file also protects every other module and package form
      (`<dir>/<name>.py`, `<dir>/<name>/`) of each top-level repository name
      the closure imports, in each directory it imports them from
      (`SIGNING_IMPORT_NAMES` x `SIGNING_IMPORT_DIRS`, present or not). This
      covers `scripts/dependency_lock/__init__.py` and `scripts/scripts/`,
      which answers `from scripts import` once a heredoc has appended
      `scripts/`. Both lists are data, derived and pinned upstream like
      `SIGNING_CLOSURE`.
    - `check` refuses any tracked compiled Python file, anywhere in the
      fork: `.pyc`, `.pyo`, `.so`, `.pyd` or a `__pycache__/` entry. That
      covers an extension module and an unchecked hash-based `__pycache__`
      file, which Python loads without reading the source.
  - **One source of truth.** The generator holds the Verifier's list as
    data and imports nothing from the checkout. An upstream unit test
    (`tests/test_gap_codeowners.py`) asserts that its protected set equals
    those lists plus the named gap additions. The GitLab hygiene job fails
    when the committed file differs from the generator output, whose owners
    it reads back from that file, when a `CODEOWNERS` or
    `docs/CODEOWNERS` exists, or when a compiled Python file is tracked.
  - **The check runs untouched.** A new top-level name matches no entry of
    the 17.0 file until it is regenerated, so only the hygiene check catches
    it. The check is the job's first step and runs as
    `python3 -I`, so nothing a group-only change can edit runs before or
    inside it. Every documented `write` and `refresh` also
    runs as `python3 -I`, so a planted module cannot alter the generated
    file (maintainer, 2026-11-02).
- **Required verification met** (in the gap) means all of the following:
  - The latest pipeline on the MR head is green, every job ran, and the
    clean-JUnit gate passes. For `load` and `agent-probes` that gate also
    requires the report to hold exactly the tests the job's selection
    collects, and for `agent-probes` the named witnesses GitHub's
    acceptance requires of that lane (`LANE_WITNESSES` in
    `scripts/acceptance_evidence.py`).
  - The required approvals are present.
  - The MR body lists each [live-stack](../live-stack.md#verification-minimums)
    row the diff selects, with the GitLab job that produced it (`hygiene`,
    `lint`, `test`, `hazards`, `sim`, `gate-l1`, `load` or `agent-probes`)
    or NOT RUN. `scripts/gitlab_lanes.py` maps each classifier lane to its
    job; `gate-l1` also produces the `eval_retrieval` lane, as on GitHub.
  - Rows with no GitLab producer (browser, HA, packaging, semantic eval)
    are NOT RUN in development for now (Q7). A change that
    selects them is verified only through a gap-release rehearsal (§5). A
    NOT RUN required row is not a pass.
- **acceptance.py and the Verifier** stay in the tree byte-identical and
  inert. They need `gh` and GitHub check-runs, and no gap job runs them.
  Their protected list is reused as data, and so is one rule of
  `scripts/acceptance_evidence.py`: the `agent-probes` gate calls its
  named-witness check (`require_witnesses`), which needs neither `gh` nor a
  check-run. `scripts/acceptance_evidence.py` is on the gap's protected
  list: it holds the named witnesses the `agent-probes` gate requires. The
  second named approval is the gap's Verifier decision.
- **Reading AGENTS.md in the gap:** "PR" means MR, and "yonatan895" means
  the gap maintainer group. Agents open draft MRs, are not code owners or
  named approvers, and never approve, mark ready or merge.

## 7. Issue references

GitHub issues are public. The dev kit carries an offline snapshot of them,
refreshed with each kit (Q9).

- Text written after this ADR, upstream and in the site layer, writes
  `GH#NNN` for a GitHub issue and `GL#NNN` for a gap GitLab issue (Q6).
- A bare `#NNN` in a committed file predates this ADR and means GitHub. It
  is not rewritten, because a rewrite would conflict on import.
- In GitLab issue and MR text, a bare `#NNN` is GitLab's own.

## 8. Dev workspace image and dev kit (D3)

- **One image** (`images/Containerfile.devkit`, under the existing base-pin
  check) serves the bastion, the dev pod and the runner jobs. It is
  UBI-based and holds:
  - the CPython 3.14 GIL build, the pinned Task and Helm 4;
  - the dev environment installed from the hash-locked `requirements.dev.lock.txt`
    wheels, which are bind-mounted for the install only (D-7);
  - `oc` and `skopeo`, plus git-core, openssl, sha256sum, tar, gawk and
    diffutils (`cmp`), from an exact RPM NEVRA list, so drift fails the
    build. GPL-licensed RPMs are accepted. Every command the gap scripts call
    has a recorded provider (`tests/helpers_devkit_commands.py`), checked against
    the recipe in unit CI and against a built image by
    `tests/devkit_image_contracts.py`;
  - the session login helpers (`mfr-session-login` and its logout);
  - the coding agents' tools: herdr-core and OpenCode, pinned by sha256 and
    verified during the connected-side build, with a hardened offline OpenCode
    config whose managed policies let OpenCode's server load plugins only from the
    root-owned `/etc/opencode/plugins/` and start no MCP server; the controller TUI,
    whose own plugin loader has no policy, starts in a root-owned empty directory
    ([agents VM](../agents-vm/controller.md#controller-plugins)).

  It runs under `restricted-v2` with an arbitrary non-root UID. The
  checkout's own source is used in place, so development installs no
  dependency and builds no image. `prepare_python.py --kit --venv DIR` gives
  the checkout a venv layered over that environment, with only the checkout
  installed editable.
- **The bastion** runs the Linux-only operator path. It is a pod on this
  image under its own ServiceAccount, with no RBAC (D-2) and no Secret
  mount. At session start the operator's own `oc` on Windows pipes in two
  credentials:
  - the short-lived `oc login` token (D-3), `oc whoami -t | oc exec -i
    mfr-bastion -- mfr-session-login`, into a kubeconfig that targets
    `kubernetes.default.svc` with the CA from the `kube-root-ca.crt`
    ConfigMap;
  - the existing registry robot auth, `oc get secret <robot> -o jsonpath=… |
    oc exec -i mfr-bastion -- mfr-session-login --registry`, into
    `/run/mfr-session/private/auth.json`.

  Both live only in `/run/mfr-session/private/`, inside
  the memory-only `/run/mfr-session/`. `oc logout`
  revokes the token; logout or pod deletion removes both.
- **The Windows operator path** pushes the first image, since no site image
  carries `oc` and `skopeo`. The literal runbook
  (`docs/runbooks/devkit-windows.md`) runs five
  steps (verify the kit, push the image, create the bastion, copy the kit into it, open the session and install), pushing with `oras.exe cp --from-oci-layout-path` and creating
  the bastion with `oc process --local | oc apply`.
  - **Trust anchor.**
    The kit and the release bundle each ship a `.sha256` file that the
    runbook compares with `Get-FileHash`, which catches corruption and the
    wrong version. For the kit it is `SHA256SUMS.sha256`, the fingerprint
    of the signed `SHA256SUMS`; the runbook then checks every member
    against `SHA256SUMS`. Against tampering, the connected side publishes both
    SHA-256 fingerprints on GitHub (the release comment or record). The
    operator carries the first 16 hex characters of each by a route separate
    from the transfer and checks them by eye on Windows. Both checks pass
    before any push and before any token reaches a pod. A verifier inside
    the kit cannot vouch for itself, so the bastion's signature checks come
    after the anchor and are trusted only because of it. For the same
    reason the Windows check is the **anchor bootstrap** below, published
    with the anchor and never taken from the kit: it compares the
    fingerprint of `SHA256SUMS` with the anchor, then every file in the kit
    directory with `SHA256SUMS`, refusing extra, missing, changed and linked
    files. The runbook's step 1 is a convenience copy that a test keeps
    byte-identical, and every runbook command then runs by absolute path.
  - **Fallback:** if Windows cannot push, stream the kit's static Linux
    `oras` and its image layout into a pod from the previous release's agent
    image, already in the site registry, and push from inside. That image
    has no `tar`, so the runbook streams each file through `oc exec -i … dd`
    instead of `oc cp`.
  - **Proof** splits three ways: Linux CI, a GitHub-hosted
    `windows-2025` job (D-6) and recorded site steps.
- **Kit key (Q3).** `scripts/devkit_key.py` computes one SHA-256 over a
  fixed, ordered list of pin files that upstream owns and protects:
  `requirements.dev.lock.txt`, `locks/cp314-linux-x86_64.json`,
  `scripts/tools/task-pin.txt`, `scripts/tools/helm-pin.txt`,
  `scripts/tools/oc-pin.txt` (the version the platform team names, D-6b),
  `images/devkit-packages.txt` and
  `images/Containerfile.devkit`. `scripts/tools/devkit-pin.txt` records the
  key and the image digest.
  - The image is pinned by manifest digest.
  - The default `CI_PYTHON_IMAGE` in `.gitlab-ci.yml` names that digest, and
    a unit test asserts it matches the kit pin.
  - The gap leaves the project-level variable unset, so each branch's
    pipeline uses the kit for its own lock.
  - **A stale pin** (D-8) is refused at kit pack time and by the release
    gate. A dependency PR does not have to re-pin.
- **RPM image.** The UBI repositories serve only the latest build of each
  package, so a rebuild from the exact NEVRA list fails as soon as one of
  them moves. The RPM stage is therefore its own image,
  `qdrant-pdf-rag-devkit-rpms`, built from `images/Containerfile.devkit-rpms`
  (the pinned UBI base plus the exact list) by
  `.github/workflows/devkit-rpm-image.yml`.
  - Its RPM key (`scripts/devkit_key.py --rpms`) covers that recipe and
    `images/devkit-packages.txt` under its own domain prefix. Main pushes
    the image by digest. It reads `:<RPM key>` first, and while that tag
    can be read, builds and fetches nothing. It creates the tag only on
    the registry's exact "not found" answer, so an existing tag never
    moves. A PR whose RPM key equals the pin smoke-tests the pinned image
    instead of building.
  - Until `images/devkit-rpms-pin.txt` exists, the kit recipe resolves the
    RPMs itself in a stage identical to the RPM recipe. One pin PR, after
    the factory publishes, records the reference and its RPM key there and
    starts the kit recipe `FROM` that reference, with an offline check
    that the image's package list equals the repository's.
  - With that pin, `devkit_key.py --check` refuses a stale RPM pin (D-8,
    as for the kit pin) and a kit recipe that starts from another image.
    The base-pin check admits exactly the pinned reference, for the kit
    recipe only. The licence binding and the kit SBOM read the base from
    the RPM image's recipe. That the pinned digest was built from that
    recipe rests on the factory's set-once key tag; no kit check reads the
    tag yet.
  - Once switched, a kit is reproducible from the pinned RPM image rather
    than from the live repositories, and an RPM security update is a
    deliberate re-resolve of the list.
- **Built connected-side only.** The connected factory builds the image, as
  it builds product images. The gap only verifies the kit and copies the
  image into the site registry. Gap releases (§5) are the only builds
  in the gap, and each one needs an approved issue.
  The factory (`.github/workflows/devkit.yml`) does not rebuild an image it
  already has. If a PR's key equals the pin, it checks the pinned image
  instead. A push to main skips a key whose tag exists; a manual dispatch
  still builds. UBI serves only the latest build
  of each RPM, so `.github/workflows/devkit-rpms.yml` checks weekly that every
  pinned NEVRA is still served, before the next real build needs it.
- **The kit** is a signed directory of plain files, separate from the
  release bundle: `mfr-devkit-<key>/`, packed by `scripts/devkit/pack.sh`.
  The site transfer rule forbids top-level archives and links are unsafe,
  so the kit, like the release bundle's loose signed members, has no
  top-level `.tar` and no links; the image is an OCI layout directory whose
  `blobs/sha256/<hex>` names are NTFS-safe. It holds:
  - the image as an OCI layout. The dev wheels ship only as its installed
    environment, with no wheelhouse (D-7, 2026-10-31);
  - a pinned `oras.exe` (`scripts/tools/oras-windows-pin.txt`, shipped as
    the extracted binary) and the static Linux `oras` for the fallback, the
    bastion template and the Windows runbook;
  - for the agents VM: its scripts (`agents-vm/`: `agents_vm.py`, its
    package, the site file template), its Windows runbook
    (`agents-vm-windows.md`), and the pinned Windows herdr-core (at the
    image's core version) and herdr-app, extracted
    (`scripts/tools/herdr-core-windows-pin.txt`, `herdr-app-windows-pin.txt`);
  - `MANIFEST.txt`, recording the key, the image digest, the pin-file
    digests, the upstream commit it was built from and the snapshot time;
  - `sbom.json`, the third-party notices and the licence check;
  - `SHA256SUMS`, signed with the connected release key (Q4), and
    `SHA256SUMS.sha256`;
  - a verify/install script (`scripts/devkit/install.sh`), run in the
    bastion after the trust anchor: the signature against
    `SNEAKERNET_TRUSTED_PUB` (required, and never the kit's own key file),
    every member, an inventory equal to `SHA256SUMS`, the MANIFEST against
    the members, then a skopeo copy and the digest read back from the
    registry and from the pod's `imageID`;
  - the GitHub issue snapshot (`issues.json`: the issues listed in
    `scripts/devkit/snapshot-issues.txt` with all their comments; a
    credential-shaped string refuses the pack).
- **Cadence (D-9).** A release ships a new kit only when the key changes, and
  the release MANIFEST names the key in a `devkit_key:` field. A gap release
  needs no build inputs (§5, no build step), so no kit carries them. The first kit
  rides with the signed release candidate, before the fresh install. A
  re-sign under the same key is
  allowed when only the issue snapshot changes: the MANIFEST records the new
  snapshot time, and the image digest is unchanged.
- **Storage (D-10).** The bastion `/work` PVC is 30 GiB, in the
  production namespace. The dev PVC is 20 GiB, in the CI namespace.
- **`agent_doctor` refuses a kit/lock mismatch** with a fixed message that
  names the kit to request (`mfr-devkit-<key>`). Outside a kit image,
  connected development keeps today's checks.

### The anchor bootstrap (verbatim)

`scripts/devkit/pack.sh` prints this text with the anchor, and the release
record publishes both. The operator types `$Kit` (the kit directory) and
`$Anchor` (the 16 hex carried separately), then pastes these three lines into
Windows PowerShell 5.1 and continues only on the `PASS:` line. This copy is
authoritative; the copy in `docs/runbooks/devkit-windows.md` must be
byte-identical (`tests/test_devkit_pack_install.py`).

<!-- devkit-anchor-bootstrap -->
```powershell
$r=Get-Item -LiteralPath $Kit -Force;$f=Join-Path $r.FullName 'SHA256SUMS';$w=New-Object 'Collections.Generic.Dictionary[string,string]';$e=$null;if($r.Attributes -match 'ReparsePoint'){$e='the kit directory (link)'}elseif(-not(Test-Path -LiteralPath $f -PathType Leaf)){$e='SHA256SUMS (missing)'}elseif((Get-FileHash -Algorithm SHA256 -LiteralPath $f).Hash.Substring(0,16) -ne "$Anchor".Trim()){$e='SHA256SUMS (fingerprint is not the anchor)'}else{foreach($l in [IO.File]::ReadAllLines($f)){$p=$l -split '  ',2;if($p.Count -ne 2 -or $p[0] -cnotmatch '^[0-9a-f]{64}$' -or $w.ContainsKey($p[1])){$e='SHA256SUMS (malformed)';break};$w[$p[1]]=$p[0]}}
if(-not $e){$b=$r.FullName.TrimEnd('\','/').Length+1;foreach($i in Get-ChildItem -LiteralPath $r.FullName -Recurse -Force){$n=$i.FullName.Substring($b).Replace('\','/');if($i.Attributes -match 'ReparsePoint'){$e="$n (link)";break};if($i.PSIsContainer -or $n -cin 'SHA256SUMS','SHA256SUMS.sig','SHA256SUMS.sha256'){continue};if(-not $w.ContainsKey($n)){$e="$n (not in SHA256SUMS)";break};if((Get-FileHash -Algorithm SHA256 -LiteralPath $i.FullName).Hash -ne $w[$n]){$e="$n (differs)";break};[void]$w.Remove($n)};if(-not $e -and $w.Count){$e="$(@($w.Keys)[0]) (missing)"}}
if($e){"FAIL: $e. Do not use this kit: transfer it again, and report it if this repeats."}else{'PASS: the kit matches the anchor and SHA256SUMS exactly.'}
```

## 9. Extension surface (open question 2, decided)

The names the gap builds on are a **public API**, limited to this list:

| Category | Derived from |
|---|---|
| `airgap.env` keys | Every key `airgap.env.example` assigns or shows commented out, plus `RETIRED_KEYS` |
| Chart values that site config sets | The value paths `map_values.py` writes when every optional block is selected, plus the Qdrant paths `deploy.sh` sets |
| Task names and operator script flags | Every task `task --list` shows (all tasks are in scope); the flags each `airgap:` task's script parses; the import script's `INPUTS` (§4) |
| `gap/` paths | The §3 table |
| Release bundle layout | The tarball, member and MANIFEST field names `pack.sh` writes, which include everything the import script (§4) reads |

- **Change rule.** Removing or renaming an item ships only with both:
  - a migration path: the old name keeps working, or it is refused with a
    fixed message naming the new one (the `RETIRED_KEYS` pattern for retired `airgap.env` keys);
  - a `- removed` line in [the release notes](../release-notes.md).

  A task or flag left under its old name only to refuse is a rename too. An
  added item needs only a snapshot refresh.
- **Retirement.** An item may be removed with no successor when an accepted
  ADR that names it (as `<item>` or `<category>:<item>`, a bundle member or
  script flag by its bare name, or for a chart value a parent path of at
  least two segments, each as a whole token) retires it; its
  release note reads
  `` - removed `<category>:<item>`; retired by ADR-NNNN ``. A retired task
  needs nothing more: invoking it already fails. Every other category is an
  input an operator, a values file or the gap can still supply, so its owner
  keeps an executable fixed refusal naming the old item, and a test names
  it. Helm schema text alone does not count.
- **Migration evidence** is in the category's owner file, never in a note:
  - a key: its `RETIRED_KEYS` entry;
  - a task or flag: its refusing stub in the taskfile or script;
  - anything else: a fixed refusal line in the owner (`map_values.py` or
    `deploy.sh`, the packer or a bundle reader, or the import script).

  Only an executable refusal counts, not a comment, docstring or bare
  string. A refusing stub may use a `{ ...; }` group but no condition. The
  old and new names match as whole tokens. A `RETIRED_KEYS` entry is itself
  a migration and stays.
- **Enforcement.** `scripts/extension_surface.py` derives the list from the
  code. `tests/test_extension_surface.py` fails with a fixed message when the
  list differs from the snapshot `tests/fixtures/extension-surface.json`, or
  when a release note names a migration the code does not provide.
  - The refresh, `.venv/bin/python scripts/extension_surface.py --write`,
    refuses a removal without both.
  - A removed item stays in the snapshot, so its migration stays checked.
  - The values derivation selects every optional block through one fixed
    input in that script. A new optional block extends that input.
- **In the gap.** The import writes `$R/release-notes.diff` (§4). A gap
  patch that changes the surface also changes the snapshot.
- **Out of scope.** The protected list and generator command line (F4), the
  kit key inputs and `agent_doctor` message (F5) and the `Upstream-Release:`
  trailer stay with their owners. They are not part of this API.

## Considered options

- **Keep one shared history.** This is impossible while nothing leaves the
  gap.
- **Rebase gap commits onto each release.** This rewrites the published
  `main` and needs force-pushes.
- **Import releases as unrelated snapshot commits.** Every import becomes a
  whole-tree diff, and ancestry and blame are lost.
- **Deploy gap code from a checkout.** This is unsigned and unrehearsed, and
  it runs next to the live service. Rejected (Q1).
- **Dev kit as new release-bundle members** (the alternative to D3). Every release
  would carry the toolchain over the slow transfer path, even when the lock
  is unchanged.
- **Build the dev environment in the gap from wheels.** It needs an
  interpreter the gap lacks, and it is a build without an issue.
- **No stability promise for extension points** (open question 2). Imports
  would find breaking renames only when a gap patch or site config fails.
- **CI in the production namespace, with the runner manager as accepted
  trust** (D-1 as decided on 2026-10-28). Replaced on 2026-10-30
  by the CI namespace (§2). RBAC cannot narrow the manager's Secret reads
  and admission never sees them, so the manager could have read every
  production Secret.
- **A platform-run runner manager** (the other D-1 option). Not pursued: the CI
  namespace confines the manager without a platform-run service.
- **The product's LiteLLM key for the coding agents.** Rejected on
  2026-10-30. A copy in the CI namespace would share the product's rate
  limit and budget, hide coding traffic in its logs and spend, and make a
  dev pod leak a production rotation.
- **An in-memory-only GitLab credential** (the first D-4 proposal). Rejected for a scoped
  project access token Secret (§2).
- Amendment 2026-12-08 (maintainer's decision): prompts and rule data loaded
  outside a release, and a signed channel for evidence leaving the gap, were
  considered and not adopted; a prompt or rule change is a release.

## Consequences

- **AGENTS.md** already carries the new wording:
  - The "one history" bullet is "Air-gapped GitLab is a downstream fork"
    with a link here.
  - The hard boundary "private configuration" reads "outside the fork's
    `gap/config/`" (Q2). On GitHub, the F3 check keeps `gap/` absent.

  The file stays under 8192 bytes. The MR and gap-maintainer reading is in
  §6, because the root file has no room for it.
- **Trade-off.** Gap development has first-hand production context, but
  weaker models do it, on the live service's cluster. Its learning does not flow
  back upstream. Every import reverts and re-applies every gap patch, so each
  patch adds two commits per import, and a patch the release breaks stays
  set aside until its issue is reworked.
- **Stable extension points** are the public API that §9 defines.
- **Owner documents** change in the follow-up PRs:
  - [deployment policy](../deploy.md#deployment-policy) and
    [CI policy](../deploy.md#ci-policy): the CI job image becomes this
    repository's dev kit image, CI runs in its own namespace, and
    verified-release enforcement is added;
  - the live-stack GitLab job map;
  - the [task-runner](../task-runner.md#installation) gap workstation
    recipe;
  - the bootstrap guide, which takes over §4 and §5;
  - [licensing](../licensing.md): GPL-licensed RPMs in the workspace image
    (§8).
- **Prerequisites.** "Pipeline green" means nothing until the GitLab
  pipeline runs on a real runner, a unit test that skips in GitLab is fixed,
  and the GitLab CI parity gaps are closed: a mutable CI image tag and no
  job timeouts, `sh` being bash there and dash on GitHub, different pytest
  plugin loading and a serial sim, and `agent_doctor` checking only git for
  the unit profile.

## Follow-up items

| Item | Scope | Verifier-owned |
|---|---|---|
| F1 | Done: outside dry-run, load, deploy, ingest, validate and retire-legacy refuse a checkout that is not a verified signed release. The trust anchor is required. The opt-out needs `CI_REHEARSAL=1`. Tests go in the air-gap shell suites. The live bundle lanes export the packing job's key as the anchor; hermetic fixtures from plain trees set the opt-out | Lanes and taskfiles: yes |
| F2 | Done: two origin-bound trust anchors (`SNEAKERNET_TRUSTED_PUB` for upstream, `SNEAKERNET_GAP_TRUSTED_PUB` for gap, files in `/work/anchors/`) and the signed MANIFEST `origin:` field. The guard, `bootstrap.sh` and load accept only the declared origin's anchor; the import accepts only `origin: upstream`; the dev kit install refuses an upstream anchor that is the gap key. Left to F6: the gap pack, the key runbook, and pre-promotion verification of a gap bundle by the installed release's code, with build isolation from the anchors and `/work` | The `taskfiles/airgap.yml` operator-key bridge: yes. The rest: no |
| F3 | Done: `tests/test_hygiene.py` fails on GitHub Actions when `gap/` or `.gitlab/` exists | No |
| F4 | Done: `scripts/gap_codeowners.py`, its equality test and the GitLab hygiene check (§6) | No |
| F5 | The dev kit (§8): the image, kit key and factory build; the kit pack, install and Windows path (with `prepare_python.py --kit`); the pin, the `agent_doctor` refusal, the `.gitlab-ci.yml` default and the owner docs (with `scripts/gap/ci_status.py`) | `agent_doctor.py` and `prepare_python.py`: yes. `devkit_key.py` is not a unit-evidence input: both import it only to word the refusal, with a fixed fallback. The factory workflow is separate from `e2e.yml` and not an acceptance producer: no |
| F6 | The gap release pipeline, as designed and approved on 2026-11-21 (§5): increment 1 is `scripts/gap/release.sh` (classify, pack, assemble, verify), the signing helper, the `gap_*` MANIFEST fields and their checks, the [runbook](../runbooks/gap-release.md) and the [record template](../gap-release-record.md); the signing and rehearsal workspace roles; increment 2 the layer replacement; then the gate table and the §5 D8 guard. Amendment 2026-12-08 (maintainer's decision): the Kind lane with a visible `src/` change is merged as the end-to-end proof of this path; a release driver is not part of F6. | Pack and taskfiles: yes |
| F7 | Done: `scripts/gap/import_release.sh` from §4, with its throwaway-repo tests. §4 links to it | No |
| F8 | The owner-document updates listed under Consequences | No |
| F9 | Isolation of the production and CI namespaces (§2): the manifests, the proof script and a Kind lane with a negative control, before the fresh install, including the runner registrations and their configuration | Lane taskfile: yes. Manifests and proof: no |
| F10 | Done with §9: the surface snapshot, its test, the release notes file and the release-procedure step | No |
| F11 | GitLab CI iteration (§2): the sharded unit job, `interruptible` jobs, the `gate` and `wip` runner tags, and lane selection on branch pipelines, with the GitHub/GitLab parity test | No |

## Open questions for the maintainer

1. **Namespaces.** Answered in §2.
2. **Extension points.** Decided in §9.
3. **The gap release gate.** Decided with the F6 design (§5 D5): the record states of §5
   step 4, strict, with a visible waiver.
4. **The build mechanism.** Decided with the F6 design (§5 D1, D3): no build step; layer
   reuse and replacement in the bastion, signing outside it (§5).
5. **F9 + F5 decisions D-1 to D-10.** Closed (status block).
