# Third-party licensing and release obligations

This file records what the repository can establish from its own pinned artifacts
and what a release must carry. It is **not legal advice and not an approval**:
a declared license, an SBOM or a passing check never settles whether a component
may be distributed or used. Decisions marked **owner decision** belong to the
maintainer and the organization's qualified legal/open-source owner.

Status: partially implemented. The record, the check and the bundled notices
exist. No entry is `pending-owner-decision`: every restricted-class entry carries an
owner disposition (`approved` or `excluded`), and `pymupdf` is approved as an owner decision, an explicit exception to waiting for qualified legal confirmation
(withdrawn if confirmation is refused or the use changes). No entry is unresolved.
The per-release approval is `release_approval` in `licenses/inventory.json`, bound
to the release scope digest. Any later dependency, pin or notice change voids it, and
`check --release` then fails until a new approval is recorded.
A licence item closes on a documented owner disposition, never on CI alone.
Decision owners: `licenses/inventory.json` (the record),
`scripts/license_inventory.py` (check and notices), `scripts/airgap/pack.sh`
(bundle member), `scripts/airgap/reference-docs.json` (the reference doc set pins), `scripts/devkit/pack.sh` (the [dev kit](#dev-kit) gate), and this
file (obligations, options).

## Responsibility boundaries

| Category | What it is | Who is responsible |
|---|---|---|
| Public code | This repository, Apache-2.0 per `pyproject.toml` and `LICENSE`. Its license does not cover dependencies. | Maintainer |
| Transferred artifacts | Both app images (wheels, base layers, htmx, BM25 weights), Qdrant/OpenObserve/otelcol-contrib/oauth-proxy images, the optional Open WebUI image once its pin is recorded, vendored chart, Task binary, repo bundle, the reference docs member. Only these are what a release gives to the enterprise. | Release owner; obligations below |
| Local model simulation | Weights a developer downloads for local gateway/embed runs. Not in any image, chart or bundle. | Each developer or CI owner, per upstream model license |
| Platform model service | Production reasoning/embed/rerank models behind the gateway. This repo consumes HTTP endpoints; it does not redistribute weights. | Platform team and its consumption agreement |
| Protected corpus | Vendor manuals/runbooks. Never in git or a bundle. Rights to hold and process them are a separate corpus-governance decision. | Corpus owner; protected records |

## What is recorded and how it is derived

`licenses/inventory.json` holds one record per locked runtime wheel (66) and per
non-Python component (21, including the three non-distributed boundaries above),
plus one `reference-docs` record per upstream doc set (37; [below](#reference-docs)).

- **Python wheels** are derived offline from the exact locked wheel bytes (66,
  METADATA `License-Expression`, `License` field or classifier, plus license-file
  names and SHA-256). `evidence` says which; all 66 come from wheel bytes.
  `license_spdx` is the normalized value and `spdx_basis` says how: 46 declared
  expressions, 16 normalized from the `License` field, 3 from classifiers, 1 from
  license-file text (`py-rust-stemmers` declares nothing). A reviewer must treat
  normalized values as claims to confirm, not as findings. `fastembed` 0.9.1
  declares `License-Expression: Apache-2.0` and `pillow` 13.0.0 declares
  `MIT-CMU`; both are permissive and `declared`.
- **Other components** record the license the upstream project declares or the
  vendored license text (`spdx_basis`), bound to the exact bytes: `images.txt`
  pin and digest, chart archive and its inner `LICENSE`, htmx files, Task pin and
  license digest, BM25 manifest, skills license/notice. Image labels recorded in
  this repository: none. The only archives observed locally (an older pack) carry
  no license label on Qdrant, so image licenses are the upstream
  project's, with layer contents not enumerated.

License classes (conservative, from `license_inventory.py`): `permissive`,
`weak-copyleft` (MPL, LGPL), `strong-copyleft` (GPL), `network-copyleft` (AGPL),
`election-required` (dual license without a recorded election), `proprietary`
(`LicenseRef-*`), `unknown`. AND takes the most restrictive operand; an OR whose
alternatives differ needs a recorded `elected` value. Runtime wheel result: 63
permissive, 2 weak-copyleft (`certifi`: MPL-2.0; `tqdm`: MPL-2.0 AND MIT), 1 network-copyleft
(`pymupdf`, AGPL elected; owner decision, legal confirmation waived as an explicit exception). 16 wheels are binary; their declared license may not describe native
libraries vendored inside them (numpy lists 17 license files; most others one; the `cryptography` wheel statically links OpenSSL, under its own Apache-2.0 terms, which its three license files do not enumerate).
The build profile is not shipped and is not inventoried; the dev profile ships only in
the [dev kit](#dev-kit), which has its own section.
`check` fails if a locked runtime wheel has no record or a record has no locked wheel,
so the 66 are exactly the runtime profile of `locks/cp314-linux-x86_64.json`.
Four wheels (`flatbuffers`, `loguru`, `onnxruntime`, `tokenizers`) ship no license
file; their upstream texts are bound in `licenses/texts/` and rendered into the notices.

<a id="dev-kit"></a>
## Dev kit (ADR-0009 §8)

The signed dev kit (`scripts/devkit/pack.sh`, `mfr-devkit-<key>/`) is a separate
artifact from the release bundle, packed only when its key changes. Its records are
the `devkit` section of `licenses/inventory.json`, with their own approval, because
`check` reconciles `python` with the runtime profile exactly and the release
`approved_digest` must not move when only the kit changes (or the reverse).

| Kit component | Record | Licence source |
|---|---|---|
| Runtime wheels (66) | the release `python` records, reused | as above |
| Dev-only wheels (17) | `devkit.python`, bound to `requirements.dev.lock.txt` | `generate --kit --wheelhouse` on the factory's dev wheelhouse (`dependency_lock.py prepare --profile dev`; exact locked bytes) |
| RPMs (26, `images/devkit-packages.txt`) | `devkit.components`, kind `rpm`, bound to the NEVRA | RPM `License` header tag from the pinned image's rpmdb (`devkit.evidence`) |
| Task, Helm, oc, `oras.exe`, Linux `oras` | `devkit.components`, kind `tool`, bound to the pin's `version`, `sha256`, `license` and `license-sha256` | the pin's `license:` line; `task-LICENSE` and `oras-LICENSE` checked against their pinned digests |
| herdr-core, OpenCode (in the image) | `devkit.components`, kind `tool`, bound to `images/devkit/agents/<tool>-pin.txt` the same way, plus the committed licence text (`bind.files`), whose digest must equal the pin's `license-sha256` | herdr-core: Apache-2.0, the archive's `LICENSE` (the build checks it equals the committed copy); OpenCode: MIT, the repository `LICENSE` at tag v2.4.4 (commit `5b84793f`), because the archive has none. The image carries both texts, and herdr's `THIRD-PARTY-NOTICES`, under `/usr/share/licenses/`; the kit notices carry both licence texts |
| Windows herdr-core and herdr-app (kit members `herdr-core-windows/`, `herdr-app-windows/`) | `devkit.components`, kind `tool`, bound to `scripts/tools/herdr-core-windows-pin.txt` and `herdr-app-windows-pin.txt` the same way; `notice_member` is each directory's `LICENSE`, checked against the pin's `license-sha256` | herdr-core: Apache-2.0 AND MIT (herdr's LICENSE; Microsoft's ConPTY, MIT, with its licence and NOTICE in `THIRD-PARTY-NOTICES/`); herdr-app: Apache-2.0, its `THIRD-PARTY-NOTICES` carrying the bundled crates', fonts' (SIL OFL 1.1) and other inputs' texts. The kit ships each archive's files whole beside the binaries |
| rg, fd, ast-grep, uv (in the image) | the same, from `images/devkit/agents/<tool>-pin.txt`; a further licence text (a dual licence's other text) is pinned in the pin's `license-also` (`NAME=sha256`), which the record binds, and each committed text in `bind.files` must equal `license-sha256` or a `license-also` digest | rg: MIT OR Unlicense, fd and uv: MIT OR Apache-2.0, each with both texts; ast-grep: MIT (tag `LICENSE`, the archive has none) |
| UBI base, project | `devkit.shared`: the release records `image:ubi9-python-314-minimal` and `project:mainframe-rag` | the `FROM` digest of `images/Containerfile.devkit` must equal the shared base record's digest; when that recipe starts `FROM` the pinned RPM image (`images/devkit-rpms-pin.txt`), the `FROM` digest of the RPM image's recipe `images/Containerfile.devkit-rpms` must equal it instead |

RPM tags are free-form. `license_declared` keeps the tag verbatim. `license_spdx`
keeps SPDX terms, and maps a Fedora legacy abbreviation only where
fedora-license-data (commit `cbd8b74c`) gives exactly one identifier (`GPLv2`,
`GPLv2+`, `GPLv3+`, `ASL 2.0`, `ISC`, `Sleepycat`, `Public Domain`). `BSD`, `MIT`,
`LGPLv2`, `LGPLv2+`, `GFDL` and `BSD with advertising` each map to several, so they
become `NOASSERTION` (class `unknown`), are named in `ambiguous_terms`, and stay
`pending-owner-decision`. A tag with parentheses is kept whole as `NOASSERTION`
rather than split. The wheel classifier table also maps the exact MPL 2.0 classifier
(`pathspec` declares only that).

Recorded decisions: `crun`, `diffutils`, `git-core` and `tar` (GPL only) are `approved` under the
owner decision that GPL-licensed RPMs are acceptable in the workspace image.
The 19 RPMs with an ambiguous term are `approved` under the owner's approval of all
kit licences, each under its RPM `License` tag as recorded, and for an OR tag
whichever alternative applies. The herdr-core and OpenCode records are permissive and
`declared`. `devkit.approval` binds the approved kit scope digest; a kit whose digest
differs (a new RPM, wheel or tool, or a changed tag) needs a new decision. A change to
a shared record (the UBI base) moves both the kit and the release scope digest, so
both approvals need a new decision.

The gate: `pack.sh` runs `license_inventory.py check --kit` before it pulls anything.
`--kit` is the kit's `check --release`. It fails with fixed `FAIL` lines when:
- a dev wheel, RPM or tool pin has no record, or a record differs from its pin
  (every pack refuses this);
- an owner decision is open: a kit-scope record is `pending-owner-decision`, awaits
  legal confirmation, or is `excluded` (the image installs the exact pinned set, so
  exclusion never removes a component);
- `devkit.approval` is absent, or its `approved_digest` differs from the kit scope
  digest, which `check --kit` prints. The digest covers every kit record, shared
  ones included; decision fields are excluded.

The gate is enforced by default, whatever the signing key, and MANIFEST records
`license_gate: enforced`. The one exception is `pack.sh --license-rehearsal`, which
needs `CI_REHEARSAL=1` and is refused with `SNEAKERNET_KEY_TRUSTED=true`. It runs
`check --kit --rehearsal`, which reports the open decisions and the approval as
`UNRESOLVED` and still refuses a missing or drifted record. It records
`license_gate: rehearsal` and the open items in MANIFEST and the notices. The
kit's `install.sh` refuses a kit without `license_gate: enforced` unless it is given
`--rehearsal`. Only the `devkit-proof` CI transport proof uses either flag; the gap
runbook uses neither. Record each decision as for the release, then set
`devkit.approval.approval_ref` and `approved_digest` to the printed digest.

The kit's `THIRD-PARTY-NOTICES.txt` comes from `notices --kit`. It lists every
component: each wheel, each RPM with its NEVRA and verbatim tag, each tool with its
pin, and the shared base and project, with class, status and approval. It carries
the project `LICENSE`, the base RPM list, the bound wheel texts, `task-LICENSE`
(extracted from the verified pinned Task archive) and `oras-LICENSE`. RPM and wheel
licence texts ship in the image (`/usr/share/licenses`, `<dist>.dist-info`). Helm
and oc ship no licence file in the kit; their Apache-2.0 text is the one in
`oras-LICENSE`. No source or written offer is carried for GPL or LGPL
RPMs; that is decision 3 below.

Refresh after a kit pin change: on the connected side, read the tags with
`rpm -qa --qf '%{NAME}-%{EPOCHNUM}:%{VERSION}-%{RELEASE}.%{ARCH}\t%{LICENSE}\n'`
in the new image, and prepare the factory's dev wheelhouse with
`python3 scripts/dependency_lock.py prepare --profile dev` (the hash-locked bytes the
image installs). Then run `generate --kit --wheelhouse DIR --rpm-licenses FILE`.
Use the wheelhouse, not installed `--site-packages`: installed dist-info gives
different evidence fields and moves the kit digest. A
changed tag drops that RPM's decision fields. A new restricted record is seeded
`pending-owner-decision`, never approved.

<a id="reference-docs"></a>
## Reference docs

The bundle member `reference-docs.tar.gz` ([deploy](deploy.md#reference-docs))
carries 37 upstream doc sets pinned in `scripts/airgap/reference-docs.json`. Each set
has one component record, kind `reference-docs`, id `docs:<set>`, bound by
`bind.reference_docs` to the manifest row's `url`, archive `sha256` and
`license_files`, with `license_spdx` equal to the row's `license`. `check` fails when
a manifest row has no record, a record names a set the manifest lacks, or the
archive, licence files or licence differ; the records are in the scope digest, so a
re-pin voids the release approval. Every record is `approved` under the owner's
blanket licence approval of the reference doc sets, which names the Open WebUI licence, the AGPL-3.0 PyMuPDF and OpenObserve docs and
the CC-BY-4.0 attribution for opentelemetry.io and Kubernetes. Classes: 30
permissive, 3 `unknown` (the CC-BY-4.0 sets: Kubernetes, opentelemetry.io and Helm;
the checker does not class CC-BY), 2 network-copyleft (PyMuPDF, OpenObserve), 1
weak-copyleft (Hypothesis, MPL-2.0), 1 proprietary (`LicenseRef-Open-WebUI-License`).
Every record carries an obligation.

What the member does for those obligations: each set's licence and notice files ship
unmodified beside its docs (`reference-docs/sets/<set>/`, named in `INDEX.md` and in
the notices); the docs are an unmodified subset of the pinned source; the CC-BY-4.0
attribution (work, authors, source URL and commit, licence, "unmodified subset") is in
the record's obligation, the notices and `INDEX.md`.

The three upstream manuals that publish no licence (Qdrant
`qdrant/landing_page`, `open-webui/docs`, `openobserve/openobserve-docs`) are
excluded by owner decision, which overrides the blanket approval's risk acceptance. A set without an upstream licence cannot be expressed in the
manifest: `reference_docs.py` refuses `NOASSERTION` or an empty licence-file list.
`INDEX.md` points readers to the Qdrant API specs, the vendored Qdrant skills and the
Open WebUI and OpenObserve READMEs instead.

## Docs-only tooling (not in the inventory)

The Sphinx API reference is built from `site-src/reference/requirements.docs.lock.txt`
(28 wheels, `--require-hashes`) by the Pages workflow only. It is not in any
image, wheelhouse, bundle or `locks/`, so `licenses/inventory.json` does not
list it. Declared licenses of the tools: Sphinx BSD-2-Clause, Furo MIT,
docutils (public domain/BSD; its metadata also lists GPL for optional parts, not
used by the build), Jinja2/Pygments-family BSD, `certifi` MPL-2.0, `requests`
Apache-2.0, `typing_extensions` PSF-2.0. The published HTML embeds Sphinx and
Furo static assets (BSD-2-Clause, MIT) and credits both in its footer.

## Owner decisions

Recorded by the maintainer (owner of record: yonatan895).
Each entry in `licenses/inventory.json` carries `status`, an opaque `approval_ref`
and a `decision` object (`owner`, `date`, `disposition`, plus item-specific fields);
`decision` does not move the scope digest. The maintainer is not the qualified legal
owner: these are maintainer dispositions, not legal approvals.

| Component | Recorded state |
|---|---|
| `pymupdf` 1.28.2 | `elected: AGPL-3.0-only`, scoped to ingest and operator-run offline tools (`decision.scope`). `approved` by the maintainer's owner decision, an **explicit exception** to waiting for qualified legal confirmation: unmodified, internal, not offered to users over a network. **Withdrawn** (back to `pending-owner-decision`) if legal confirmation is refused, or the use changes (modification, distribution outside the organisation, network exposure of pymupdf itself); the release then needs a new decision or the Artifex commercial licence. Not a legal approval; the AGPL obligations below stand. |
| `flatbuffers`, `loguru`, `onnxruntime`, `tokenizers` | `approved`. Upstream license texts (locked version's tag, source URLs in the inventory) are in `licenses/texts/` and rendered into `THIRD-PARTY-NOTICES.txt`. |
| Qdrant image | `approved` on the upstream Apache-2.0 license. Layer contents are not inventoried. |
| OpenObserve OSS v1.1.2 image | `approved` (ADR-0006): AGPL-3.0 (`network-copyleft`) accepted for the unmodified upstream binary run as a separate service; it is transferred unchanged with the source reference upstream v1.1.2, and any modification or Enterprise-feature change needs a new decision. Layer contents are not inventoried. |
| otelcol-contrib 0.160.0 image | `approved` on the upstream Apache-2.0 license; NOTICE content of image layers is not enumerated. |
| UBI 9 base image | `approved` on the UBI EULA after RPM-list extraction: 116 packages (name, version, license tag) from the rpmdb of the pinned digest in `licenses/ubi9-python-314-minimal.rpms.txt` (hash-bound, rendered into the notices). License tags are declared RPM metadata; any source offer would be a separately approved packaging change. |
| oauth-proxy image | `approved` to transfer as an **external dependency**: the Red Hat image is shipped unmodified, not built here (`distributed_by_repo` stays true because the bundle carries it). Escalation, if transfer becomes a problem: maintainer, then platform team. Licence `MIT AND LicenseRef-Red-Hat-Registry-Terms`: the upstream `openshift/oauth-proxy` LICENSE at release-4.14 is MIT; the registry terms still govern the image. |
| Open WebUI images (optional docs front end, ADR-0007) | Recorded as a maintainer disposition (ADR-0007 L1), status `approved` (ADR-0007 and ADR-0008 accepted). `LicenseRef-Open-WebUI-License`: BSD-3-Clause terms plus a branding clause, not OSI-approved (v0.6.6 and later), so the checker classes it `proprietary`. Conditions kept in the record: branding unmodified (no custom name, logo, theme or injected CSS) and at most 100 users; any change needs a new decision. Two records: the derived image (`qdrant-pdf-rag-openwebui`, the bundle member; the factory adds only an ownership/permission layer) and its upstream slim build base (`open-webui/open-webui`, provenance like the UBI line, shipped only as the derived image's base layers). The upstream base is pinned to the v0.13.4-slim index `sha256:0c4439e7…` (upstream LICENSE sha256 `5f1bd74c…c232`); the derived image is pinned to its registry manifest digest, to which the record is bound, `sha256:43a12b28e82d…` (the v0.13.4 build); pack skips the member while a pin reads `sha256:PENDING`. The maintainer owns patching: monthly agent-prepared upstream imports, each a dedicated pin-bump PR (ADR-0007 P1). |
| IBM Plex fonts | `approved`; `OFL-1.1` is a permissive class in the checker. |
| BM25 weights (`Qdrant/bm25`, rev `22b8d2af71a7`) | `approved`: the Hugging Face model card at that revision declares `license: apache-2.0` (`https://huggingface.co/api/models/Qdrant/bm25/revision/22b8d2af71a76161e18dd432d2cee0eefa66e412`, checked 2026-10-23). Re-check if the revision changes. |
| Corpus rights | Out of scope here by design; recorded as an excluded boundary. |

`python3 scripts/license_inventory.py check` prints open items as `UNRESOLVED` on every
run so they stay visible; `check --release` fails while any remain.

## Obligations by license class

What the license texts themselves require when a copy is passed on. Section numbers
are those of the standard texts (SPDX identifiers in the inventory). This is a reading
of the texts for planning, **not legal advice or a settled conclusion**; whether an
obligation is triggered by a given delivery is an owner decision (next section).
"Transfer" means putting the images or bundle in the enterprise's hands.

| Class (inventory count) | Conditions the text states | What the bundle carries today |
|---|---|---|
| Permissive: MIT, MIT-0, BSD-2/3, 0BSD, Zlib, CC0, MIT-CMU, PSF-2.0, OFL-1.1 (63 wheels; htmx, Task, skills, Plex, BM25 declared) | Keep the copyright notice and permission/license text with copies (MIT, MIT-CMU, PSF-2.0; BSD-2/3 for binary form in the documentation or other materials supplied). BSD-3 adds no use of the author's name to endorse. Zlib: mark altered versions. OFL-1.1: keep copyright and license with each copy; the font is not sold on its own; Reserved Font Names unusable for modified versions. 0BSD and CC0 state none. | Wheel license files stay in each image under `<dist>.dist-info`; the four wheels without one have bound texts. Vendored asset licenses are in the notices file. |
| Apache-2.0 (22 wheels, counting expressions that include it; Qdrant image, otelcol-contrib image, chart, project) | Section 4: give recipients a copy of the License; keep copyright, patent, trademark and attribution notices; if the Work has a NOTICE file, carry its attribution text in a NOTICE file, in documentation or in a display; mark changed files. | License files in `dist-info`; chart `LICENSE`, project `LICENSE` in the notices. Three wheels (`fastembed`, `prometheus-client`, `requests`) carry a `licenses/NOTICE` file, which stays in their `dist-info`; NOTICE content of image layers is not enumerated. |
| Weak copyleft: MPL-2.0 (`certifi`; MPL part of `tqdm`) | Section 3.1: Covered Software stays under MPL in Source Code Form. Section 3.2: for an Executable Form, the recipient must be told how to obtain the Source Code Form by reasonable means, in a timely manner, at no more than the cost of distribution. Section 3.3: a larger work may carry other terms if the MPL rights in the covered files are not restricted. File-level scope. | The wheels are unmodified upstream bytes; their license files are in `dist-info`. No source pointer or source copy is carried. |
| LGPL (no wheel; 43 of 116 UBI RPMs carry an LGPL tag) | LGPL-2.1 sections 4 to 6 and LGPL-3.0 sections 4 to 6: notice, license text, source for the library (or an offer), and the recipient's ability to relink or replace the library. | RPM names, versions and declared tags in `licenses/ubi9-python-314-minimal.rpms.txt` (rendered into the notices); not the license texts or sources. |
| Strong copyleft: GPL (no wheel; 23 UBI RPMs tagged GPL without LGPL, such as `bash`, `coreutils-single`, `grep`, `sed`) | GPL-2.0 section 3 and GPL-3.0 section 6: pass object code only with the Corresponding Source, or with a written offer for it (GPL-3.0: valid for at least three years), or the other means the section lists. | Same RPM list. No source and no offer. Whether these base-layer packages trigger the duty for this delivery is the open source-offer question below. |
| Network copyleft: AGPL-3.0 (`pymupdf`, if elected) | Sections 4 and 5: keep notices and the license text; a modified work is licensed as a whole under the AGPL. Section 6: object code is conveyed with the Corresponding Source by one of the listed means. Section 13: if the Program is modified, users who interact with it remotely must be offered its Corresponding Source. The "combined work" and "interacting remotely" readings are the owner's. | The wheel's one license file is a single line naming both licenses; it holds no AGPL text. The notices file does not carry AGPL-3.0 text or any source. |
| Proprietary or terms-bound: Red Hat UBI EULA, Red Hat registry terms (oauth-proxy), Artifex Commercial | Defined by the agreement, not by a standard text. None of those texts is in the repository; none was fetched. | Recorded as a license reference and owner decision only. Contracts stay in protected records. |
| Not transferred: platform models, local simulation weights, vendor corpus | Governed by their own agreements; excluded boundaries in the inventory. | Nothing. |

Facts the table rests on: counts come from `licenses/inventory.json` (declared metadata,
not findings); the UBI counts come from the RPM header tags, which are declared metadata
too and use free-form strings. `numpy` and other binary wheels may vendor native
libraries under licenses their top-level metadata does not name (numpy's metadata lists
17 license files); pack-time inspection of those is not implemented.

## What the owners must decide

These are legal or maintainer calls. Nothing here is decided by the repository.

| # | Decision | Who | Options | What each implies for the bundle |
|---|---|---|---|---|
| 1 | PyMuPDF: AGPL-3.0 or Artifex commercial (see the record below) | Qualified legal owner; maintainer recorded A, scoped to ingest and operator-run offline tools, as an owner decision (legal confirmation waived as an explicit exception; withdrawal conditions in the record below) | A: AGPL. B: commercial. C: replace the parser. D: exclude the ingest path. | A: add the AGPL-3.0 text to the notices, and a source mechanism that works offline (a hash-pinned source archive of the exact PyMuPDF and MuPDF version in the bundle, or a written offer the enterprise accepts); the owner decides which means and whether the project's own code is covered. B: no AGPL text or source; record an approval reference, change `elected`, no contract or key in git. C and D: separate approved issues. |
| 2 | Does transferring the images or bundle to the enterprise count as distribution or conveying, and does the enterprise's own operation count as network use? | Qualified legal owner | Internal use only, conveyed to a separate legal entity, or something else | If conveying: source duties of the table apply to PyMuPDF, MPL wheels and the GPL/LGPL base-layer RPMs. If not: notices only. |
| 3 | Source offer for base-layer GPL/LGPL RPMs and MPL-2.0 wheels | Qualified legal owner; packaging is a separate approved change | Carry sources or an offer; rely on the base image provider's offer; conclude no duty | Carrying sources makes the bundle larger and adds hashed members to `SHA256SUMS`; relying on a provider needs that provider's terms recorded. |
| 4 | Combination with Apache-2.0 project code | Qualified legal owner | Accept the combination under the elected license; keep ingest as a separate program boundary | No code change; the answer only sets what the notices and any offer say. |
| 5 | Final release approval for this exact inventory | Maintainer with the legal owner | Record `release_approval` with `approved_digest` | `check --release` stays failing until decisions 1 to 3 are recorded; any later change to a dependency, pin or notice voids the approval. |
| 6 | oauth-proxy transfer terms (Red Hat registry terms) | Maintainer, escalating to the platform team | Ship unmodified as an external dependency (recorded), or exclude | Excluding drops the image from the bundle. |
| 7 | Corpus rights | Corpus owner | Out of scope of this inventory | None; the corpus never enters a bundle. |
| 8 | Open WebUI License (branding clause, non-OSI) for the optional front end | Maintainer (ADR-0007 L1) | Accept for the unmodified-branding, at most 100 users pilot (recorded), or refuse | Refusing is an ADR-0007 no-go: the image leaves the bundle and `openwebui.enabled` stays false. Changing branding or exceeding 100 users needs written permission or an enterprise licence and a new decision. |

<a id="pymupdf"></a>
## PyMuPDF decision record

Status: **election recorded and approved as an owner decision, an explicit exception to legal confirmation.** The repository does not choose, purchase,
replace or relicense anything. This section lays out facts and options.

Observed facts (source inspection and package metadata, 2 October 2026):

- `pymupdf==1.28.2` is a runtime dependency (`pyproject.toml`, `requirements.lock.txt`),
  a native wheel installed in both application images.
- Its METADATA states "Dual Licensed - GNU AFFERO GPL 3.0 or Artifex Commercial
  License". The wheel's only license file is that one line; it contains no AGPL or
  commercial text and does not say AGPL "only" or "or later". Artifex's own terms
  were not fetched (no network) and are the authority to read.
- Import sites (re-inspected 28 November 2026): the ingest path
  (`mainframe_rag/ingest/ibm_pdf.py`, `ingest/run_ingest.py`), two scripts
  (`scripts/gate_l1.py`, `scripts/make_synthetic_pdf.py`) and three operator-run
  offline tools: `mainframe_rag/tools/text_to_pdf.py`,
  `mainframe_rag/tools/text_check.py` (added 9 December 2026: it opens no PDF
  and loads PyMuPDF only through `ingest/ibm_pdf.py`, whose document record and
  sanitiser the text-document reader shares) and
  `mainframe_rag/eval/page_image_arm.py`. That last module imports PyMuPDF only
  inside its `_pymupdf` helper, which two functions call: `render_page_png`
  (page rendering) and `renderer_available`, an importability check that runs
  before a run's first model call. Nothing else in the module uses PyMuPDF.
- Serving processes (28 November 2026): the long-running serving processes
  the chart starts from the agent image (the agent app `mainframe_rag.agent.app`,
  including the console and Open WebUI-facing routes; the feedback service; the
  team-tool gateways), the MCP adapters, and the operator CLI and feedback
  export/report/purge tools do not import PyMuPDF when their entry module loads.
  `tests/test_answer_core.py` checks this in a fresh interpreter for every serving
  entry module. It also requires every launch target the repository names to be
  classified as serving or as ingest/offline. Statically, it pins the three
  function-level PyMuPDF import paths and the ingest-only functions that can reach
  them, apart from imports and calls resolved by `getattr` or string. The agent
  image still contains the PyMuPDF wheel and the ingest and operator-run offline
  tools that load it; running those is within the elected scope (ingest and
  operator-run offline tools).
- The project itself is Apache-2.0; the repository records no election and no
  commercial grant.

Questions only the owner can answer: does transferring the images or bundle to the
enterprise count as distribution; is the ingest job, the agent, or both a
network-facing use that the chosen license reaches; does the chosen license permit
combining PyMuPDF with Apache-2.0 code as shipped; and does an existing Artifex
agreement already cover this use.

| Option | What it involves | Cost to this repository |
|---|---|---|
| A. Rely on AGPL-3.0 | Owner confirms obligations (notices, corresponding-source availability, network-use clause, combined-work terms) for the real deployment and records the election. | Notices in the bundle (done for the declared text, see below); any source-offer mechanism the owner requires. |
| B. Artifex commercial license | Procurement and coverage check by the authorized owner. Contract and keys stay in protected records. | Record only an approval reference; no keys or terms in git. |
| C. Replace the parser | A different PDF library or a separately authorized rewrite. | Large: ingest parsing is extraction-rule code (`extraction_rules_version` change, forced re-ingest, golden/holdout re-baselining); needs its own approved issue. |
| D. Exclude or scope | Do not ship the ingest image/path to this enterprise, or ship only where the owner decides no distribution occurs. | Release scoping change; `status: excluded` with the reason. |

**Owner decision: A, scoped to ingest and operator-run offline tools.** The election
is recorded (`elected: AGPL-3.0-only`, `decision.scope`). The maintainer approved it
as an **explicit exception** to waiting for the qualified legal owner's confirmation
(`decision.legal_confirmation: waived-by-owner-decision`).
`decision.legal_confirmation` is required on every entry with an `elected` choice and must
be one of `pending`, `confirmed` or `waived-by-owner-decision`; any other value, or a
missing key, fails `check`. `check --release` refuses any entry whose value is
`pending`. The disposition is **withdrawn** and the item returns to pending if legal
confirmation is refused, or the use changes (modification, distribution outside the
organisation, network exposure of pymupdf itself); the release then needs a new
decision or option B. Not a legal approval.

The scope covers the ingest Job and tools an operator runs offline from a shell
(`tools/text_to_pdf.py`, `eval/page_image_arm.py`); the basis is unmodified,
internal use, not offered to users over a network. `tools/text_check.py` is
such a tool too: it opens no PDF, and loads PyMuPDF only because the
text-document reader shares `ingest/ibm_pdf.py`'s document record and
sanitiser. Its `stored` check is run by an operator as its own process (in the
agent pod, for the read-only key), never by the serving process. A serving process
that imports PyMuPDF, or a network-reachable renderer, is outside this scope and
needs a new decision (`decision.scope` in the inventory).

## What a release must satisfy

1. `python3 scripts/license_inventory.py check` passes (CI and `pack.sh` run it; a
   changed dependency, wheel hash, image digest, vendored asset, chart or notice
   file fails with fixed messages before any image is pulled). Optionally add
   `--wheelhouse DIR` / `--site-packages DIR` to re-derive license metadata from
   the actual wheelhouse and flag a license or license-file change.
2. `check --release` passes: no `pending-owner-decision` entry and a
   `release_approval` whose `approved_digest` equals the current inventory scope
   digest. Any later dependency, license or asset change makes the approval stale.
   `pack.sh` deliberately does not run `--release`, so a draft bundle can still be built. Running `check --release` on the packed
   commit is an explicit handoff step, recorded in the sign-off list of
   [release-record](release-record.md#sign-off-and-handoff).
3. The bundle carries `THIRD-PARTY-NOTICES.txt` (signed member in `SHA256SUMS`,
   required by `bootstrap.sh`, copied to `dist/`): the license/class/status of every
   component and wheel, the open owner decisions, the approval state, and the full
   texts of the project LICENSE, the Qdrant chart LICENSE, htmx, the Qdrant,
   Matt Pocock and pstack skills licenses and notices, and Task (`task-LICENSE`), and for
   each reference doc set its source archive and where its licence texts sit in
   `reference-docs.tar.gz` (the texts themselves ship there). It is
   deterministic and readable without any tool beyond a text viewer.
4. Python license texts travel inside each image (`<dist>.dist-info`), not in the
   notices file. Pack-time verification of license files inside the actual image
   layers is not implemented.
5. Source-offer duties apply only where the owner finds them for a component
   (candidates: GPL/LGPL packages in base layers, AGPL if elected). The repository
   has no mechanism that delivers third-party source; if the owner requires one,
   that is a separately approved packaging change.
6. Keep the approval reference, contracts, license keys and corpus agreements in
   protected release records. Publish only the sanitized disposition.

Recording a decision: set the entry's `status` to `approved` (or `excluded`) with
an opaque `approval_ref`, and for a dual license set `elected`; then set
`release_approval.approval_ref` and `approved_digest` (the digest `check` reports
through `notices`). Do not write a decision on the owner's behalf.

## Refresh

In a dependency or pin change, run
`python3 scripts/license_inventory.py generate --wheelhouse DIR [--site-packages DIR]`
on a host that has the new wheels, review the diff (a changed declared license is re-seeded with a warning and a
new package is `UNRECORDED` until reviewed; decision fields are kept, so re-do the
owner approval for any changed component), then re-run `check`. `generate` never
marks anything approved.
