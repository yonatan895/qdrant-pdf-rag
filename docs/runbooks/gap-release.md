# Gap release runbook (ADR-0009 §5, F6 increments 1 and 2)

How a commit on the fork's protected `main` becomes a signed gap release
that the installed release verifies before anyone deploys it. Owner:
[ADR-0009 §5](../adr/0009-gap-fork.md#5-gap-releases), which records decisions
D1–D12.
The record each release fills in is the
[gap release record template](../gap-release-record.md).

## What a gap release can carry

- The cumulative delta from the base upstream release (`git diff
  --no-renames gap_base <tag>`) may touch only paths on the allow-list in
  [`scripts/gap/allowlist.py`](../../scripts/gap/allowlist.py): the site
  layer (`gap/`, `.gitlab/`), `charts/mainframe-rag/`, `deploy/`,
  `Taskfile.yml`, `taskfiles/`, `.gitlab-ci.yml`, `airgap.env.example`,
  docs, tests and evals, and `.agents/`/`.claude/` except what feeds a
  copied member. No step is built or executed (D1).
- A change under `src/`, or under `scripts/` where `.dockerignore` lets it
  into the images, replaces the app images' `COPY src/` or `COPY scripts/`
  layer ([layer replacement](#layer-replacement)). Refused inside them:
  `scripts/dependency_lock.py`, the `scripts/tools/*-pin.txt` pins and the
  reference-docs definitions. Without such a change, each app archive is the base
  release's bytes under the new commit's member name. A change to a lock,
  pin, Containerfile, licence input or any other refused path is never
  released from the gap: report it upstream (D2). Inside
  `charts/mainframe-rag/`, a nested `charts/` subtree (vendored subchart)
  and any `Chart.lock` are refused too: third-party chart code would reach
  the deployment with no licence or provenance record. So are the docs Pipe
  and the rating Action (`files/openwebui/docs_pipe.py`, `rating_action.py`):
  Open WebUI integration inputs not shown safe for gap releases. The allow-list sees
  paths only, so it cannot see a `dependencies:` edit in `Chart.yaml`.
- `release.sh classify` lists every changed path with its verdict.

## Layer replacement

[`scripts/gap/image_layers.py`](../../scripts/gap/image_layers.py), run by
pack and again by verify (D1):

- **Unchanged trees.** When the tagged commit's `src` and `scripts` trees
  and `.dockerignore` equal the base commit's, each base app archive is
  reused byte for byte and no layer is read: the self-check below does not
  run, because no new bytes are written.
- **Self-check.** Otherwise the tool first rebuilds both tree layers of both
  base archives from the *base* commit's git objects, under the base's
  `.dockerignore` and with each entry's time read from the base layer, and
  requires each to equal the base layer byte for byte (its `diff_id`). A
  failure means the Containerfile, `.dockerignore` or the factory's builder
  changed and the tool no longer models the build: nothing is packed, and
  the change goes upstream.
- **Replacement.** A layer whose content (names, types, modes, bytes)
  differs is rebuilt from the tagged commit and written **uncompressed**,
  every entry dated with the commit's committer time, so its blob digest is
  its `diff_id`. Only that layer's descriptor, its `rootfs.diff_ids` entry
  and the config and index descriptors change; the config's other bytes are
  the base build's, so its `created` and history times are stale (the
  packing record lists them). Both images get the same new layer. The new
  `agent`/`ingest` digests reach `MANIFEST.txt`, `sbom.json` (image
  digests and `installed_python` archive and config hashes) and the
  packing record (replaced indexes and `diff_id`s).
- **Archive binding.** A replaced app archive is a deterministic function
  of the signed base archive and the tagged commit. Pack keeps an existing
  `out/` member, and verify accepts a signed one, only when it equals that
  archive byte for byte (`index.json`, `oci-layout`, member order, tar
  headers and end padding included); anything else is refused, never
  overwritten.
- **Registry digests.** `load.sh` pushes without `--preserve-digests`, so
  the push recompresses a replaced layer: the registry's manifest digest
  then differs from the `MANIFEST.txt` `*_digest` line, while the config
  digest, the image identity [deploy](../deploy.md) checks, is unchanged
  (observed with skopeo 1.22.2 and `registry:2`).
- **Refusals** (one fixed `STOP:` line each; release the change upstream):
  a base archive whose config and layers disagree, or without exactly one
  layer per COPY step; any other base layer that touches `/app/src` or
  `/app/scripts`; a `.dockerignore` that differs from the base's or uses a
  form the tool does not model (`!` exceptions); a symbolic link, submodule
  or other non-regular entry the build would copy; a non-ASCII path or one
  over 100 bytes in the image; and a replaced layer the allow-list did not
  flag (the allow-list's `.dockerignore` model and the tree disagree).
- **Cost.** On the 1335a9f7 bundle with a one-line change in each tree,
  pack took 28.6 s and the Python process that ran classify, pack,
  assemble and verify peaked at 78 MB resident (`ru_maxrss`; its git
  children at 105 MB), measured on
  2026-12-02; again 28 s and 77 MB after pack and verify began to rebuild
  each replaced archive's hash. The scratch and `out/` directories stay on
  `/work`.

## Before the first release

- The installed release (the workspace the guard verifies) contains
  `scripts/gap/release.sh`. Every command below runs from that workspace,
  so a change to these tools takes effect one release later.
- Both anchors are plain files in `/work/anchors/` and are **exported in the
  process environment**: `release.sh` ignores `airgap.env`, except that
  `rehearse-check` (step 7) reads the rehearsal and installed workspaces'
  deploy settings the way `deploy.sh` does. The gap release stage variables
  of steps 7 and 8 (`GAP_REHEARSAL_*`, `GAP_PROMOTE_IDENTITY`) are read from
  the process environment only, too (`airgap:config check` reports them as
  such when `airgap.env` sets one).

  ```sh
  export SNEAKERNET_TRUSTED_PUB=/work/anchors/upstream.pub
  export SNEAKERNET_GAP_TRUSTED_PUB=/work/anchors/gap.pub
  export TMPDIR=/work/tmp   # bundles unpack to GBs; the pod's /tmp is small
  ```

- The base upstream bundle (tarball and `.sha256`) of the release the fork's
  last import came from is retained; its sha is the newest
  `Upstream-Release:` trailer on `main`.
- A read-only GitLab credential reaches the bastion through git's own
  credential mechanism in the memory-only session directory, never in the
  URL (site fact: not yet issued).

## Key ceremony (once; again on rotation)

The gap maintainer runs it. The bastion never holds a private key, a
passphrase or a credential that can sign (D3).

- **Vault transit (preferred, when the site Vault supports it).** Create a
  non-exportable `rsa-3072` transit key; bind a policy that allows only
  `<mount>/sign/<key>` to the named key holders. On the maintainer's
  workstation, read the public key and normalise it:

  ```sh
  VAULT_ADDR=https://vault.site.example VAULT_TOKEN=... \
    python3 -I sign_vault.py vault-pubkey --key-name <key> --out gap.pub
  ```

  It must print an RSA-3072 key and its fingerprint (`PUBKEY v<n> <sha256>`).
  Then, from where signing will run (the workstation, or the `sign-vault`
  pod), run the read-only transit probe:

  ```sh
  VAULT_ADDR=https://vault.site.example VAULT_TOKEN=... \
    python3 -I sign_vault.py vault-probe --key-name <key> --receipt vault-probe.jsonl
  ```

  It reads the key, signs a fixed probe message (never a `SHA256SUMS`) with
  PKCS#1 v1.5 and SHA-256 and verifies it with the bootstrap's `openssl`
  command. Its receipt is one JSON line per check (`pass`, `fail` or
  `inconclusive`, HTTP status codes, booleans, the key version and the
  public key fingerprint; never the address, key name or token); exit 1 when
  a check failed, 2 on a configuration error, 3 when it stopped on an
  unexpected error (the receipt still whole, the rest `inconclusive`
  `probe_error`, the summary naming only the exception class). `vault.key_type` needs a non-exportable `rsa-3072` key;
  `vault.public_key_export`'s `fingerprint_sha256` must equal the
  `vault-pubkey` fingerprint. A key holder whose policy allows only
  `sign` gets `vault.key_read` `forbidden` and an `inconclusive`
  signature check: run it with the token that read the public key.
  Add the Vault address to the isolation proof's site values (`VAULT_CIDRS`,
  `VAULT_PORT`): the proof then requires every workspace role, the bastion
  included, to be blocked from it. Leave the `VAULT_CIDRS` line out only when
  the site has no Vault; the record then lists `vault` under
  `optional_classes_unset`. A line that is present but blank or `[]` is
  refused.
- **Fallback, without Vault.** Generate a passphrase-encrypted RSA-3072 key
  in the zero-egress signing pod
  ([`deploy/workspace/sign.template.yaml`](../../deploy/workspace/sign.template.yaml):
  no `/work`, no Secret, no token, no egress, a memory-only
  `/run/mfr-session`; render it with
  `sh scripts/gap/release.sh render-role --template sign --param-file <file> | oc apply -f -`
  and delete the pod afterwards), store only the encrypted
  file in the site secret store, keep the passphrase with the key holder,
  and delete the pod:

  ```sh
  openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 -aes-256-cbc -out gap-release.key.enc
  openssl pkey -in gap-release.key.enc -pubout -out gap.pub
  ```

  Anyone who can exec into that pod while it runs can take the key and the
  passphrase: every namespace admin. That is why Vault is preferred.
- Either way: install `gap.pub` as `/work/anchors/gap.pub` (refuse to
  overwrite an existing one; rotation is a new record and a replaced file),
  record its fingerprint in `gap/records/` through an MR (the named approver
  must approve it, as for every path under `gap/records/`), and carry
  the fingerprint outside the bastion too: an upstream installed release has
  no `gap/` to read it from.

## Release steps

Working state lives in `/work/gap-release/<tag>/`, one directory per tag.
Every command either writes a member once or stops with one fixed `STOP:`
line; rerun the same command after fixing the cause.

1. **Authorise.** The approver approves a GitLab issue that names the full
   commit sha. The gap maintainer creates the protected annotated tag
   `gap-release-<n>` on that commit, which must be a merge commit on the
   first-parent chain of `main`, with exactly one `Gap-Release: GL#<issue>`
   line in the tag message. A wrong tag is never moved: abandon it and
   increment `<n>`. Pipeline status is recorded, not trusted (D4).
2. **Pack** (bastion, no cluster or registry credential: run
   `mfr-session-logout` first).

   ```sh
   sh scripts/gap/release.sh pack --tag gap-release-<n> --remote <read-only GitLab URL> \
     --base-bundle /work/<base>/qdrant-pdf-rag-<base sha>.tar \
     --work-dir /work/gap-release/gap-release-<n>
   ```

   It refuses a session holding a kubeconfig, registry auth or
   `SNEAKERNET_SIGNING_KEY`, verifies the base bundle against the upstream
   anchor, fetches only the tag and `main` into a bare repository, checks
   the tag, the allow-list and the ledger (its headings by the rule of
   ADR-0009 §3; outside `gap/` and `.gitlab/`, the tree equals the base
   except the paths `gap/patches.md` lists and, by content, equals the base
   with each ledgered patch replayed in ledger order as a three-way merge;
   a ledgered merge commit is refused; the replay needs git 2.32 or later,
   and the devkit image pins a later one), and
   plans both app images ([layer replacement](#layer-replacement)) before
   it writes anything, then writes `out/`, `out/SHA256SUMS` and
   `request.txt` (it unpacks the base
   into `<work-dir>/scratch/`, which it removes on entry and exit). It prints both anchor
   fingerprints, the release identity (the sha256 of `SHA256SUMS`) and
   `PACKED <sha> <identity>`. Compare the fingerprints with the recorded ones.
3. **Sign** (outside the bastion). Copy `SHA256SUMS` out, recompute its
   sha256 and compare it with the identity pack printed and with the sha in
   the issue: that reading is the authorisation (D4). Copy
   `scripts/gap/sign_vault.py` from the installed workspace (standard
   library only).
   - Vault, on the workstation:

     ```sh
     VAULT_ADDR=https://vault.site.example VAULT_TOKEN=... \
       python3 -I sign_vault.py vault-sign --key-name <key> --sums SHA256SUMS \
       --expected-identity <identity> --verify-pub gap.pub --out SHA256SUMS.sig
     ```

     It signs the prehashed digest with PKCS#1 v1.5 and SHA-256 and converts
     `vault:v<n>:<base64>` to the raw signature bootstrap verifies; plain
     `http://` is accepted only to a loopback address.
   - Vault from a pod, only when the workstation cannot reach Vault:
     [`sign-vault.template.yaml`](../../deploy/workspace/sign-vault.template.yaml)
     (egress to Vault and DNS only), rendered with
     `release.sh render-role --template sign-vault --param-file <file> | oc apply -f -`;
     pipe in the maintainer's Vault token for the one call and delete the pod.
     `render-role` runs `oc process --local` and prints nothing when any
     NetworkPolicy egress rule has no peers (`VAULT_CIDRS=[]` renders
     `to: []`, which allows every destination).
   - Fallback, in the zero-egress signing pod: pipe in `SHA256SUMS`, the
     encrypted key and `sign_vault.py`, then run
     `python3 -I sign_vault.py key-sign --sums SHA256SUMS --key gap-release.key.enc
     --expected-identity <identity> --verify-pub gap.pub --out SHA256SUMS.sig`
     (openssl prompts for the passphrase, so use `oc exec -it`), pipe the
     signature out and delete the pod.

   Copy `SHA256SUMS.sig` into `/work/gap-release/<tag>/`.
4. **Assemble** (bastion).

   ```sh
   sh scripts/gap/release.sh assemble --work-dir /work/gap-release/gap-release-<n> \
     --signature /work/gap-release/gap-release-<n>/SHA256SUMS.sig
   ```

   It verifies the signature with the gap anchor, records the identity in
   `signed.sha256` (a different `SHA256SUMS` for the tag is refused from then
   on) and writes `qdrant-pdf-rag-<sha>.tar` and its `.sha256`.
5. **Verify** (any bastion session; reads only).

   ```sh
   sh scripts/gap/release.sh verify --bundle /work/gap-release/gap-release-<n>/qdrant-pdf-rag-<sha>.tar \
     --base-bundle /work/<base>/qdrant-pdf-rag-<base sha>.tar --scratch-dir /work/tmp \
     [--remote <read-only GitLab URL>]
   ```

   In order: the release guard on the installed workspace; the member
   inventory; the signature with the gap anchor; `repo.bundle` by content
   (one `HEAD` ref equal to `sha:`, `gap_tree`, no object outside that
   history, `fsck --strict`); the base bundle against the upstream anchor; the
   allow-list and the ledger; then every member by its rule (copied members
   equal the base's signed checksums, `bootstrap.sh` equals the commit's
   blob, each app archive equals the base's or, when a tree layer changed,
   holds exactly the image rebuilt from the base archive and `repo.bundle`
   (manifest and config bytes, so every `diff_id` and layer digest, and no
   other member), and `MANIFEST.txt`,
   `PACKING_RECORD.txt` and `sbom.json` equal their regeneration). It prints
   the upstream-owned paths the release changes and `VERIFIED <sha>
   <identity>`. With `--remote` it also requires the tag to still name `sha:`.
6. **Record.** Copy the [template](../gap-release-record.md) to
   `gap/records/YYYY-MM-DD-gap-release-<n>.md`, fill it from `request.txt`
   and the pack, sign and verify output, and merge it through an MR. The
   release record is the evidence that the release was rehearsed, so the
   named approver must approve every merge request under `gap/records/`:
   the generated `.gitlab/CODEOWNERS` lists that path on its protected list
   (`scripts/gap_codeowners.py`). It starts `Promotion decision: BLOCKED`.
7. **Rehearse** in the dedicated rehearsal namespace, never the production
   namespace or a second release in it (D6): a fresh workspace with both
   anchors and `NAMESPACE` set to the rehearsal namespace, the ordinary
   `airgap:` pipeline, then the go-live checks. Apply
   [`rehearsal-egress.template.yaml`](../../deploy/workspace/rehearsal-egress.template.yaml)
   to the rehearsal namespace first
   (`release.sh render-role --template rehearsal-egress --param-file <file> | oc apply -f -`;
   an empty `GATEWAY_CIDRS` is refused). Before the pipeline, from the
   installed workspace and in the shell and kube login the pipeline will use, run

   ```sh
   sh scripts/gap/release.sh rehearse-check --rehearsal-workspace <rehearsal workspace> \
     --rehearsal-namespace <ns> --prod-namespace <live ns> \
     --rehearsal-registry <rehearsal INTERNAL_REGISTRY> --prod-registry <live INTERNAL_REGISTRY> \
     --kube-context <the rehearsal cluster's context name> \
     --candidate-manifest <bundle>/MANIFEST.txt --installed-manifest dist/MANIFEST.txt
   ```

   It resolves `NAMESPACE`, `INTERNAL_REGISTRY`, `QDRANT_RELEASE` and `KC`
   for each workspace with that workspace's own `scripts/airgap/common.sh`,
   as `deploy.sh` does (this environment over `AIRGAP_ENV` or `airgap.env`,
   then the deploy defaults), and the kube context from `KC config
   current-context`. It refuses: a workspace it cannot resolve; the installed
   workspace itself; a rehearsal `NAMESPACE` that is unset (deploy would
   default it) or equal to the installed workspace's, ignoring case and
   surrounding spaces; an installed workspace whose `NAMESPACE` is unset (its
   target is unknown); an unset `INTERNAL_REGISTRY`; no current context; a
   `KC` with arguments; a `HELM_KUBECONTEXT` other than that context; any
   typed value that differs from its resolved one; a changed third-party
   `*_digest` while the two registries are the same path ignoring case, port
   and a trailing `/` (load pushes third-party images under fixed tags); and
   a rehearsal namespace in which the deploy's `KC` lists any Deployment,
   StatefulSet, Job, Pod, PVC or Helm release Secret, or answers with
   anything but a list of objects. `HELM_KUBECONTEXT` and `KUBECONFIG` count
   as the rehearsal workspace exports them, `airgap.env` included, and the
   listing uses that `KUBECONFIG`.

   Then run the pipeline from the rehearsal workspace with the stage declared
   in the process environment (never in `airgap.env`: an assignment or
   `export` there is ignored for these, a `readonly` one is refused). Keep the rehearsal settings in that workspace's own `airgap.env`:
   inside a stage an exported value cannot be told from a file value, so the
   stages resolve both workspaces from their own `airgap.env` (or the deploy
   defaults) and refuse a stage whose `NAMESPACE`, `INTERNAL_REGISTRY` or
   `KC` differs from that, for example one exported in the shell or chosen
   with `AIRGAP_ENV`.

   ```sh
   export GAP_REHEARSAL_INSTALLED_WORKSPACE=<installed workspace>
   export GAP_REHEARSAL_KUBE_CONTEXT=<the rehearsal cluster's context name>
   sh scripts/tools/run-task.sh airgap:pipeline
   ```

   Every stage that writes (`airgap:load`, `airgap:deploy`, `airgap:ingest`,
   `airgap:retire-legacy`) refuses a gap bundle (`origin: gap`) unless a
   rehearsal or a promotion is declared, and for a rehearsal repeats the
   resolution and refusals above in its own process, before any registry or
   cluster write: the installed workspace itself, an unset or live
   `NAMESPACE`, an installed workspace that does not record its `NAMESPACE`, an unset `INTERNAL_REGISTRY`, a `KC` with arguments, no
   current context, a `HELM_KUBECONTEXT` other than that context, a changed
   fixed-tag image on the installed registry path, a stage value that differs
   from the workspace's resolution, and a context other than
   `GAP_REHEARSAL_KUBE_CONTEXT`. A later `NAMESPACE=…` override, login or
   context switch is therefore refused too. The stages do not repeat the
   emptiness check: a repeat deploy or ingest into the same rehearsal is
   allowed, so `rehearse-check` stays the step that proves the namespace
   started empty. Afterwards uninstall both
   releases, delete the namespace's PVCs and Jobs and confirm it is empty.
8. **Promote** only when every required row of the record is `PASS` or
   `INHERITED` and the approver signed off: bootstrap the same signed
   members (the sha256 of `SHA256SUMS` equals the record's identity) into a
   fresh workspace and deploy as usual, declaring the promotion in the
   process environment with that identity:
   `GAP_PROMOTE_IDENTITY=<record's release identity> sh scripts/tools/run-task.sh airgap:pipeline`.
   A stage refuses an identity that is not the bundle's, and a promotion
   declared together with a rehearsal. Promotion runs no rehearsal guard:
   that the bundle was rehearsed is still the record's to show (D9). When
   the declared `airgap:deploy` completes its rollout, it records the
   promotion in this workspace's `dist/gap-promotion.txt`. A failed
   promotion deploy, one abandoned before its rollout completed, a declared
   load, ingest or retire-legacy on its own, and a dry-run record nothing and
   never refresh an existing record. A promotion rolled back after its
   rollout completed keeps its marker: retire that workspace with step 10
   unless it will be used for rollback.
   Every later `airgap:load`, `airgap:deploy`, `airgap:ingest` or
   `airgap:retire-legacy` run from this live workspace then needs no export,
   as long as the file still names this bundle's signed identity, this
   workspace's path and directory inode, and the `NAMESPACE` and
   `INTERNAL_REGISTRY` the stage resolves. A copy of the workspace at
   another path, an edited file, another bundle bootstrapped into it, or
   another target is refused (the message names the first field that
   differs). The inode is a best-effort check only: a workspace removed and
   restored at the same path may get the same inode back, so only the bundle
   and target recorded at that path can pass there. To record it again, run
   the promotion deploy with `GAP_PROMOTE_IDENTITY` exported; its completed
   rollout rewrites the file. Never copy a promoted workspace to make a rehearsal
   workspace, and never write the file by hand. The file is an **explicit
   exception** to "no file declares a promotion": it stands in for the export and is not an
   attestation. Its basis is that the people who can write `/work` are
   exactly the people with live-namespace rights, who can export the
   identity anyway. Its residual is persistence: it covers every later
   undeclared run by anyone in this workspace until it is removed (step 10).
   If `/work` ever becomes writable by anyone without live-namespace rights
   (backups or restores by another team, another pod mounting the volume),
   the exception lapses and the design must be revisited before the next
   gap release. The identity names the bundle, not the workspace:
   the rehearsal's checks come from the `GAP_REHEARSAL_*` declaration, never
   from this one, and a declared rehearsal never reads the file. Keep the
   previous release's
   workspace and bundle, and the base bundle of each kept gap release,
   until the go-live checks pass.
9. **Roll back** to the previous signed release, upstream or gap, from its
   own retained workspace and bundle, as ADR-0009 §5 step 7 says. Rolling
   back to a gap release runs as the promotion its retained workspace
   recorded (step 8), when its `dist/gap-promotion.txt` still holds there;
   otherwise declare it with its own identity (`GAP_PROMOTE_IDENTITY`).
10. **Retire a gap workspace** that is abandoned (its release was given up
    or rolled back) or superseded, and will not be used for rollback: from
    that workspace run `rm -f dist/gap-promotion.txt` and confirm
    `ls dist/gap-promotion.txt` reports no such file. No later undeclared
    stage from it can then run as its promotion; a stage from it needs
    `GAP_PROMOTE_IDENTITY` again (step 9 if it is ever used for a rollback
    after all). Keep the retained rollback workspace's file until that
    workspace is retired too.

Bootstrap refuses a bundle that declares `origin: gap` unless
`SNEAKERNET_GAP_TRUSTED_PUB` is set (never trust on first use), and every
guard refuses gap fields on an `origin: upstream` MANIFEST.

## Kind rehearsal lane and factory differential

`kind-gap-rehearsal`, a lane of `kind-live-rehearsal` in
[`e2e.yml`](../../.github/workflows/e2e.yml) (nightly and on dispatch), runs
[`scripts/ci/gap_rehearsal.sh`](../../scripts/ci/gap_rehearsal.sh) on the
lane's own cluster. The upstream bundle that job has already bootstrapped and
deployed is the installed release. The lane adds what a site adds: a fork, a
key, a second namespace and the declarations. The release steps it runs are
this runbook's commands; what it does not run as written is listed at the end
of this section.

**Status: the lane exists and does not gate until its first green run on
`main`. Until then the job may fail without failing the workflow, so a green
workflow says nothing about this lane. A green run of the lane on the commit a
release is cut from is required before a gap release that replaces a layer is
promoted ([below](#not-yet-in-the-pipeline)). The lane, with
the promotion, the rollback and the redeploy of step 3, has run green once on
a cluster, on a branch commit, which is not a run on `main`. A recorded green run cites the `kind-gap-rehearsal`
job's own conclusion and its `gap rehearsal proved:` lines, which the lane
prints only after it observed each fact, to the step log, the job summary and
`proved.txt` in the evidence artifact.**

1. `prepare`, behind the egress boundary, with no cluster or registry
   access.
   - A throwaway fork of the installed workspace's repository: an
     `Upstream-Release:` commit, one ledgered patch, a `--no-ff` merge and
     an annotated tag. The patch changes one line: the version the agent
     already serves as `info.version` of `GET /openapi.json` gains a suffix
     of this run (`0.1.0+gap-rehearsal.<12 hex>`). No endpoint is added.
   - A passphrase-encrypted RSA-3072 key generated in the job and lost with
     the runner; its public half is this run's gap anchor, and the MANIFEST
     says `signed: ephemeral`.
   - `classify`, `pack` (in a process whose environment names no registry
     or cluster credential), `sign_vault.py key-sign`, `assemble`,
     `verify` with `--remote`, and `bootstrap.sh` with both anchors into a
     second workspace (the rehearsal's) and, from the same signed members,
     into a third (the promotion's, step 3).
2. `rehearse`, behind the boundary. The second workspace's `airgap.env` is
   the installed file followed by its own `NAMESPACE` and `IMAGE_SHA`. The
   lane parses neither file: it asks each workspace's own `common.sh` for
   the settings its stages resolve (shell quoting and comments,
   `GATEWAY_BASE_URL` fallbacks, defaults, whether tracing is bundled).
   Before `rehearse-check` the rehearsal namespace receives only kinds that
   check does not count: copies of the operator-created objects the deploy
   reads by name (the gateway key Secret, the CA ConfigMap, the pull Secret
   when one is set, the OpenObserve credentials when tracing is bundled), one
   ExternalName Service for each resolved model endpoint whose host is a
   Service of the installed namespace (its gateway stand-in, under the same
   TLS name), and the installed namespace's default-deny egress policy with
   that namespace added as a peer. Then `rehearse-check`, the two declarations,
   `airgap:load` and `airgap:deploy`. Ingest and smoke are not run there.
   The lane reads `/openapi.json` inside the agent pod of each namespace:
   - the rehearsal namespace serves this run's version;
   - the installed namespace still serves its own;
   - the installed namespace's Deployments and StatefulSets (generation) and
     Pods (identity, running image ids) are what they were before the load.
     That comparison does not see container restarts, ConfigMaps, Secrets,
     Services or volume contents, and the load pushes the fixed-tag
     third-party images again to the same registry path (`rehearse-check`
     requires their digests unchanged).
3. Still `rehearse`, behind the boundary: **promotion, rollback and redeploy**
   in the installed release's namespace, as steps 8 and 9 of this runbook
   write them. The requirement: after a layer-replaced release is deployed and
   proved, the base release is deployed again by the operator's own rollback
   procedure and is proved to serve, and the same gap release then deploys
   again. A rollback that does not restore the base fails the lane. Step 2
   left the installed release as it was; from here the lane changes it on
   purpose, and the job ends with the gap release running there.
   - Promotion (step 8). The third workspace's `airgap.env` is the installed
     file followed by its own `IMAGE_SHA`. `airgap:load` and `airgap:deploy`
     run there with `GAP_PROMOTE_IDENTITY` set to the release identity and no
     rehearsal declaration.
   - Rollback (step 9). `airgap:deploy` from the installed workspace, which
     is the base release's own retained workspace, bundle and `airgap.env`,
     into the same namespace, with no declaration. Then, read from the cluster
     and the registry:
     - every pod of the `rag-agent` Deployment is ready and runs one image
       id, the id the base release's pods had before the rehearsal; the
       registry manifest under that id has the config digest of the base
       bundle's agent archive, which is not the gap archive's;
     - each of those pods serves the base version at `/openapi.json`, so the
       visible change is gone;
     - `airgap:smoke` from the installed workspace reports `/healthz` ok and
       a search with hits (its "nothing ingested" report does not count);
     - the installed workspace is the base release's and is what it was
       before the promotion: its commit with no tracked change, its signed
       `MANIFEST.txt` (`origin: upstream`, the base `sha:`) and
       `SHA256SUMS`, no promotion marker, and the `NAMESPACE`,
       `INTERNAL_REGISTRY` and `IMAGE_SHA` its `common.sh` resolves.
   - Redeploy, the next ordinary operation after going back. `airgap:deploy`
     again from the promoted workspace with no declaration, so it runs on the
     promotion its first rollout recorded in `dist/gap-promotion.txt`. The
     pods run the gap archive's image again, under the id the promotion's
     pods ran, and serve this run's version.

   The pods are judged once no pod of the previous rollout is listed, and
   each is read by name. The lane makes the same image comparison for the
   rehearsal namespace's pods after step 2 and for the promotion. The pod
   image ids, the registry manifest digests and the archives' config digests
   it compared are retained as `images-<stage>.json` in the evidence
   artifact (`rehearsal`, `promotion`, `rollback`, `redeploy`), also for a
   comparison that failed. The archive config digests come from the lane's
   own reader, not from `image_manifest.py`.
4. `differential`, a connected build host step, so outside the boundary;
   its interpreter, base images and build inputs are fetched before the
   boundary closes. Both app images are built from a clean checkout of the
   tagged commit by `artifacts:image` with the run's wheelhouse and BM25
   inputs, exported as
   `oci-archive`, and compared with the bundle's layer-replaced archives by a
   reader that shares no code with `image_layers.py`. A difference fails the
   lane and is named in its evidence.

**Equal** means, for each role:

- the same image config apart from `created`, each history entry's
  `created`, and the values of `rootfs.diff_ids` (their number is compared);
- the same number of layers, the `COPY src/` and `COPY scripts/` layers in
  the same places, and the bundle archive's `src/` layer an uncompressed,
  replaced one;
- in every layer the same paths, each with the same type, mode, numeric owner
  and group, owner and group names, size, link target, device numbers,
  extended header records and content hash;
- the changed file present with the tagged commit's content hash.

Not compared: entry times, the order of entries in a layer, compression and
blob digests. One exception, by name: in a `__pycache__/*.pyc` file outside
the two tree layers whose header says it validates by its source's time
(flags word 0), the four bytes that record that time (header bytes 8-11) are
left out; the magic number, the flags, the source size and all compiled code
are compared, a hash-validated file is compared whole, and the number of
files that are equal only apart from those bytes is in the evidence. Two
factory builds of one tree already differ there: the signed 1335a9f7 and
5bdf0ece bundles, built from identical locks and Containerfiles, differ in
2,588 of the 7,537 entries of the dependency install layer of each app
image; with this reader all 2,588 are equal apart from those four bytes and
none differs in anything else. Otherwise those builds differ only in
`etc/shadow`, where the `rag` account's last-change
field is the build day (three signed bundles built on three days differ in
that field and nothing else of the file). The user step of both app images now
writes a fixed day there after `useradd`, in the same `RUN`, and fails the
build if it did not, so that layer's files no longer depend on the build date
and two builds on different UTC days compare equal there; its entry times, and
so its digest, still change with every build.
The source time that a time-validated bytecode file records (its bytes 8 to 11) counts among the timestamps the differential leaves out; every other byte of the file is compared, and a hash-validated file is compared whole. A green run discharges the requirement below for the commit it ran on.

Controls, each of which must be refused:

- `classify` on a second tag whose commit changes `requirements.lock.txt`:
  exit 1, the path listed as `refused`, the fixed refusal line.
- `verify` on a copy of the signed bundle in which one content byte of the
  agent archive's replaced `src/` layer is changed, with `SHA256SUMS`
  recomputed and signed again by the same key, so the signature and member
  hashes hold: the whole line `STOP: OCI image archive app-agent-<sha>.tar
  failed structural or digest verification`. The copy is read back first;
  that layer blob is its only defect. An archive that is consistent in
  itself but is not the rebuild from the tagged commit is refused by another
  check, which unit tests cover and this lane does not.
- `airgap:load` from the second workspace with no declaration: a failed
  stage with the stage guard's refusal line. `load.sh` runs that guard
  before its first push; the lane does not inspect the registry.

A rehearsal that stops prints the rehearsal namespace's listing, last events
and agent log tail to the step log, as the job's failure step does for the
installed namespace; the retained evidence holds verdict lines, ids, digests
and counts only.

What the lane does not show: the bastion's session separation (the runner
holds registry and cluster credentials; only the pack process does not name
them, and its session directory is an empty one the lane made), Vault
signing, a replaced `scripts/` layer, the ingest image running (its replaced
layer is pushed and compared, never pulled by a node), ingest or the go-live
checks in the rehearsal namespace, the record and the sign-off a promotion
needs (steps 6 and 8), a rollback across a change of the stored data or of the
Open WebUI database, a rollback to a gap release, a rollback of the other
workloads a release runs on the agent image (the feedback service, the z/OS
bridge and the team gateways are off in the lane, so the `rag-agent`
Deployment's pods are the only ones whose image the release changes, and the
only ones read), and anything OpenShift or the site registry adds. Not run as
this runbook writes them: the rehearsal namespace's egress policy comes from
the installed lane's policy, not from the `rehearsal-egress` template and
`render-role`; the rehearsal and the promotion run as `airgap:load` and
`airgap:deploy`, not as one `airgap:pipeline`, so neither the promotion, the
rollback nor the redeploy repeats the gateway probe or the ingest; and `pack`
runs with `--signed-label ephemeral --require-rsa-3072` and the lane's own
`--session-dir`.

## Not yet in the pipeline

- For layer replacement: the differential test against a factory build of the same tree and the Kind lane that rehearses a gap bundle with a visible `src/` change exist (the `gap-rehearsal` lane). A green run of that lane on the commit the release is cut from is **required before a release that replaces a layer is promoted**; a green run on another commit does not count.
- The generated gate table, the upstream-after-gap check (D8: record-only
  until the first upstream import after a gap release) and the promotion
  attestation (D9).
