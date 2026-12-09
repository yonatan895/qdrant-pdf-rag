# ADR-0021: Retire the flat-collection migration stages

- **Status:** accepted by the maintainer on 2026-12-09 (in session, relayed
  by the coordinating session: "4. Yes" to "Retire the delivery stages that
  only migrate the old flat collection, as its own change", then "1. Yes" to
  recording this ADR).
- **Context:** Release d53595e stored the corpus as a plain collection
  `mainframe_manuals` with no alias. Release 2cd8f67d added
  `scripts/airgap/retire_legacy.sh` stages that move that layout to an
  alias-published generation, and a preflight that refuses it. In-place
  ingest is retired, so no later release writes a plain collection, and every
  release from 2cd8f67d on serves only an alias-published generation. The
  stages, their in-pod program and their tests protect a migration that no
  generation-based install needs.
- **Decision:** These `retire_legacy.sh` flags are retired with no successor:
  - `--stage` (`copy` and `retire`);
  - `--space-verified`;
  - `--no-keep-ok`.

  `--rollback` without `--to`, which pointed the alias at the kept copy
  `mainframe_manuals_d53595e_keep`, is retired with them. Each refuses
  before any cluster or Qdrant call with a fixed message naming 5bdf0ece as
  the last release with the flat-collection migration. The preflight still
  recognises a plain collection (`E_LEGACY_COLLECTION`) and an alias on the
  kept copy (`E_ROLLED_BACK`), and refuses both with the same remedy.
- **Stays:** `retire_legacy.sh --rollback --confirm <alias> --to <generation>
  [--qdrant-url http://127.0.0.1:<port>]`, going back across an
  extraction-rules change, with its guards: the verified-release and gap-stage
  checks, the loopback-only writer-key URL, the key never printed, and the
  re-point's refusal of anything but a generation that served under the alias.
- **Consequences:** A direct upgrade is supported from release 2cd8f67d or
  later. An install on d53595e, or earlier, first migrates with release
  5bdf0ece by that release's runbook. Owner:
  [install and operations](../install_and_ops.md#upgrade-from-a-legacy-flat-collection).
