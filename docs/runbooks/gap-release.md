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
  `scripts/dependency_lock.py`, the `scripts/tools/*-pin.txt` pins, the
  reference-docs definitions, and the licence-tracked vendored assets under
  `src/mainframe_rag/webui/static/vendor/` (their licence record and
  notices are copied from the base, so a changed asset would ship
  unchecked). Without such a change, each app archive is the base
  release's bytes under the new commit's member name. A change to a lock,
  pin, Containerfile, licence input or any other refused path is never
  released from the gap: report it upstream (D2). Inside
  `charts/mainframe-rag/`, a nested `charts/` subtree (vendored subchart)
  and any `Chart.lock` are refused too: third-party chart code would reach
  the deployment with no licence or provenance record. The allow-list sees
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
  record its fingerprint in `gap/records/` through an ordinary MR, and carry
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
   and the pack, sign and verify output, and merge it through an ordinary
   MR. It starts `Promotion decision: BLOCKED`.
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

## Release driver

[`scripts/gap/release_driver.py`](../../scripts/gap/release_driver.py) runs
steps 2, 4, 5 and 8 and, of step 7, the workspace bootstrap, `rehearse-check`
and the pipeline, in order, by starting the commands above, unchanged. It does
**not** apply the rehearsal egress policy of step 7
(`rehearsal-egress.template.yaml`), and `rehearse-check` does not look for
it: you apply it at `STOP signature-needed` (below). The go-live checks and
the teardown of step 7 and steps 1, 3, 6, 9 and 10 are yours too. A
step's refusal reaches you with that step's exit code and message; the driver
has no flag or variable that skips or weakens one. It signs nothing and takes
no key or credential. Like every release tool it runs from the installed
release, so a change to it takes effect one release later.

```sh
python3 -I scripts/gap/release_driver.py --tag gap-release-<n> --remote <read-only GitLab URL> \
  --base-bundle /work/<base>/qdrant-pdf-rag-<base sha>.tar --work-dir /work/gap-release/gap-release-<n> \
  --rehearsal-dir <empty directory> --promote-dir <another empty directory> \
  --rehearsal-namespace <ns> --prod-namespace <live ns> \
  --rehearsal-registry <rehearsal INTERNAL_REGISTRY> --prod-registry <live INTERNAL_REGISTRY> \
  --kube-context <the rehearsal cluster's context name>
```

- **Stops** (exit 0; the stop is the last line printed).
  `STOP signature-needed` follows pack: sign as in step 3 and copy
  `SHA256SUMS.sig` into the work directory. Then log in to the rehearsal
  cluster and apply the rehearsal egress policy to the rehearsal namespace, as
  step 7 says, before you rerun: no later run waits for it, and it is what
  keeps the unpromoted candidate's pods from the production namespace and
  from Vault. `STOP promote-needed` follows the
  rehearsal pipeline and the bootstrap of the promotion workspace in
  `--promote-dir`: run the go-live checks, empty the rehearsal namespace,
  merge the record, obtain the sign-off, and put the live settings in the
  promotion workspace's `airgap.env` (a promotion run first holds them to
  the typed values: "Where a promotion goes" below). Promotion runs only when the command
  line also carries `--promote <release identity from the record>`; the
  stages check that identity as in step 8, and the state file alone never
  promotes. The run ends with `PROMOTED <sha> <identity>`; after that, a
  `--promote` value that is not that identity is refused (exit 1).
- **Sessions.** Log out before the first run (pack refuses a cluster or
  registry session). Log in to the rehearsal cluster before the run that
  follows the signature, and to the live cluster before the promotion run:
  the command line names no production context, so the driver does not
  compare the cluster a promotion goes to. Retry a failed rehearsal from the
  shell it was checked in: from one that exports another `KUBECONFIG` or
  `HELM_KUBECONTEXT` (a terminal with its own kubeconfig), `rehearse-check`
  runs again and refuses until the rehearsal is torn down, as its own line
  says.
- **Resume.** Rerun the same command line.
  `<work-dir>/release-driver.state.json` records a step once its command
  exited 0 and left what its step above states: the `VERIFIED` and
  `REHEARSE READY` lines name this release and the typed target, every
  writing stage of the rehearsal names the typed target, and the promotion
  record names this identity and this workspace. A recorded step is not
  repeated, except `verify`: it only reads, and it runs again in every run
  that executes bundle code. A step that failed or was interrupted runs
  again. Ctrl-C ends the run with one `STOP:` line and exit 130, and a
  closed output with one and exit 1: the step that was running is not
  recorded as done and may have completed, and a rerun runs it again, so
  look at the cluster before you rerun a promotion that ended this way.
- **A recorded step counts only for the inputs it was done with.** With each
  step the file keeps digests (never the values) of what the step depended
  on, and every run compares them before it skips the step:

  | Step | Inputs | When they changed |
  |---|---|---|
  | pack, assemble | the tag, the base bundle, the commit and `out/SHA256SUMS` | refused |
  | verify | the same, and the tarball's checksum file | runs again (it always does) |
  | either bootstrap | the bundle, the directory and the workspace in it | refused |
  | `rehearse-check` | the bundle and rehearsal workspace; the five typed target values and the installed workspace; and, until the rehearsal pipeline is recorded, `NAMESPACE`, `INTERNAL_REGISTRY`, `QDRANT_RELEASE`, `KC`, `KUBECONFIG` and `HELM_KUBECONTEXT` as both workspaces' `airgap.env` and the shell set them, and both MANIFESTs | runs again; when the rehearsal pipeline is already recorded, see the next row |
  | rehearsal pipeline | the bundle, the rehearsal workspace, the five typed target values and the installed workspace | refused |
  | promotion pipeline | the bundle and the promotion workspace | refused |

  A step that only reads runs again and refuses in its own words (a
  rehearsal moved to a namespace in use stops at `rehearse-check`; a
  rehearsal that failed in the namespace it was moved from still needs its
  teardown there). A
  recorded step that wrote is refused with one `STOP:` line and nothing is
  run: it completed for the old inputs, so it is neither taken as done for the
  new ones nor repeated. Give the command line the release was run with, or
  start over as under "Refused state". Of `airgap.env` only those six
  assignments enter a digest; no key and not the remote does. Settings whose
  target the file's own text does not show (anything in the file but plain
  assignments, a target value taken from a variable or a command, an exported
  `AIRGAP_ENV`) never equal a record: `rehearse-check` then runs before
  every pipeline, so a failed rehearsal must be torn down before it is rerun.
  Once the rehearsal pipeline is recorded the rehearsal workspace's settings
  are no longer compared (nothing runs there again); the typed values still
  are.
- **Where a promotion goes.** A run with `--promote` first reads
  `NAMESPACE` and `INTERNAL_REGISTRY` of the promotion workspace as its
  stages will resolve them (a non-empty value exported in the shell,
  otherwise the workspace's `airgap.env`) and goes on only when they are
  exactly `--prod-namespace` and `--prod-registry`, spelled as typed.
  Otherwise it refuses with one fixed `STOP:` line (no setting's value),
  before `verify` or any stage runs and with nothing recorded. This is stricter than step 8 by hand, which deploys
  wherever the workspace points: what you typed is where the release goes.
  A `NAMESPACE` that is not set is refused, not defaulted. The two settings
  must be readable from the file's own text, or the run is refused with the
  same line (such settings are refused, not guessed):
  every line a comment or assignments only (after an optional `export`),
  the two keys assigned with `=` to a plain value (letters, digits and
  `. _ : / -`, quoted or not), and no line with a `$(`, a `${`, a
  backtick, a `#` inside a word, a backslash at its end, a carriage
  return or a quote left open; no exported `AIRGAP_ENV`. Make the
  file plain lines, unset `AIRGAP_ENV`, and rerun.
  The same check reads the bundle's own `scripts/airgap/common.sh` in the
  promotion workspace for the form of the promotion record
  (`dist/gap-promotion.txt`: `gap_promotion`, `release_identity`,
  `workspace`) and refuses when the stage would write another form (a
  release that changes the record is promoted by hand, step 8) or a
  directory sits where the record goes (remove it). What only the deploy
  can show is read after it: that the record was written, that it names
  this identity and this workspace, and the pipeline's closing line. When
  the promotion pipeline exited 0 without one of them (other than as a dry
  run, which deployed nothing), the deploy may have been made: the driver
  records it as made and stops with one `STOP:` line and exit 1, then and
  on every rerun, and never deploys again. Confirm the promotion by hand
  (step 8); the driver prints no `PROMOTED` line for that release.
- **Settings.** After the rehearsal bootstrap, `rehearse-check` refuses
  until the rehearsal workspace's `airgap.env` holds the rehearsal settings:
  fill it and rerun. The two directories must be absent or empty before their
  bootstrap; the driver never deletes or reuses a workspace. Keep the
  rehearsal workspace until `STOP promote-needed`: before that, a recorded
  workspace that is gone is refused. `--promote-dir` becomes the live
  workspace of step 8 (the promotion record names its path, and a rollback
  to this release runs from it), so choose where it will stay.
- **Refused state** (one fixed `STOP:` line, before any step): a state file
  from another tag or another base bundle, one whose checksum does not match
  (edited by hand or torn, or written by an earlier version of the driver),
  one whose recorded step no longer matches the work directory or its
  workspace, and one whose recorded writing step was done for other inputs
  (table above). The driver never repairs a state file:
  move it aside and rerun with two new empty directories (after the
  rehearsal teardown, when the rehearsal had begun); each step then
  converges or refuses by its own rule. The driver's progress record is a
  convenience, not evidence: whoever can write the work directory can
  promote by hand. The evidence that a release was rehearsed is the release
  record (D9).
- **Gate table.** At each stop and after a failed step it prints the rows of
  the [record template](../gap-release-record.md), ready to paste, under a
  first line that says the rows come from the driver's own progress record.
  It writes
  `PASS` for four rows only (verify, the rehearsal bootstrap, the gateway
  probe, the promotion identity), `FAIL` when verify, the rehearsal bootstrap
  or the rehearsal pipeline failed, and `NOT RUN` for everything else. A row
  is `PASS` or `FAIL` only on a step recorded for this run's bundle and
  target: what a step did for other inputs is dropped, and its row is
  `NOT RUN`;
  `INHERITED` and `WAIVED` are a person's to write. It does not check the
  layer-replacement prerequisites below.

## Not yet in the pipeline

- For layer replacement: the registry round trip has run only by hand
  with `load.sh`'s skopeo commands, not through `load.sh`. A differential test against a factory build of the same tree
  and a Kind lane that rehearses a gap bundle with a visible `src/` change
  are deferred until the first gap release that replaces a layer and are
  **required before that release is promoted**.
- Gate-table rows other than the four the [release driver](#release-driver)
  fills, the upstream-after-gap check (D8: record-only
  until the first upstream import after a gap release), the promotion
  attestation (D9) and a Kind lane that rehearses a gap bundle. The driver's
  cluster steps have run only against test stand-ins.
