# Curated skills reference (repository-owned)

Invoke a registered skill (`.claude/skills`; code-review is `repo-code-review`) or read it here on demand. Project contracts, approved issues, pinned runtime
behavior and executed evidence govern their use. Use the local paths below.

## Engineering

These repository-owned entry points link unchanged upstream references and
state local compatibility rules; [provenance](../mattpocock-skills-provenance.md)
owns their source pin, license and allowlist.

- [diagnosing-bugs](diagnosing-bugs/SKILL.md): reproducible diagnosis and regression proof.
- [tdd](tdd/SKILL.md): one behavior at a time through approved testing interfaces.
- [codebase-design](codebase-design/SKILL.md): module interfaces, dependency seams and testability.
- [code-review](code-review/SKILL.md): separate Standards and Spec passes feeding the review protocol.
- [domain-modeling](domain-modeling/SKILL.md): project terminology, glossary and ADR discipline.
- [writing-for-agents](writing-for-agents/SKILL.md): skills, entry points and instruction files agents read.
- [retro](retro/SKILL.md): session retrospective proposing environment improvements.

## Measurement, impact and lifecycle

These repository-owned entry points link unchanged upstream `pstack` references
and state local compatibility rules; [provenance](../pstack-skills-provenance.md)
owns their source pin, license and allowlist.

- [benchmark-checklist](benchmark-checklist/SKILL.md): vet a measured performance number before reporting it.
- [principle-explain-the-number](principle-explain-the-number/SKILL.md): name the limiter behind a perf or eval number.
- [blast-radius](blast-radius/SKILL.md): breakage beyond the diff, with the safety fact proven by running code.
- [principle-attack-the-premise](principle-attack-the-premise/SKILL.md): test the shared premise after repeated failed fixes.
- [principle-make-operations-idempotent](principle-make-operations-idempotent/SKILL.md): converge after repeats, crashes and retries.

## Verification loop

Repository-owned entry points for pinned `pstack` copies, selected in #1403 for a
self-sustaining test, iterate and verify loop; the same
[provenance](../pstack-skills-provenance.md) record owns them.

- [principle-prove-it-works](principle-prove-it-works/SKILL.md): verify the real artifact, not a proxy.
- [create-verification-skill](create-verification-skill/SKILL.md): generate and prove a skill that drives the stack.
- [maintain-verification-skill](maintain-verification-skill/SKILL.md): re-drive every feature; triage drift and gaps.
- [principle-sequence-verifiable-units](principle-sequence-verifiable-units/SKILL.md): small units, each checked before the next.
- [principle-build-the-lever](principle-build-the-lever/SKILL.md): a rerunnable script or check instead of hand-work.
- [show-me-your-work](show-me-your-work/SKILL.md): append-only decision log audited before handback.
- [reflect](reflect/SKILL.md): per-session learnings routed to existing skills after approval.
- [correct](correct/SKILL.md): remove repeated mistake classes at the highest level that works.
- [principle-encode-lessons-in-structure](principle-encode-lessons-in-structure/SKILL.md): a recurring correction becomes a check.
- [principle-separate-before-serializing-shared-state](principle-separate-before-serializing-shared-state/SKILL.md): own state per actor; serialize only real invariants.

## Qdrant operations

These directories are verbatim upstream content from `qdrant/skills`, pinned in
[the Qdrant provenance record](../qdrant-skills-provenance.md). The set is
deliberately incomplete: Cloud, Edge, multitenancy, multi-language SDK,
deployment-choice, model-migration and search-quality skills are not vendored,
and their absence is not an error. Read a Qdrant skill only for the server
operation it covers. There is no online fallback: ignore upstream links to
`skills.qdrant.tech`, `llms.txt`, snippet search, the Cloud console or `qcloud-cli`.

- [qdrant-version-upgrade](qdrant-version-upgrade/SKILL.md): upgrade paths, compatibility, rolling upgrades.
- [qdrant-sizing](qdrant-sizing/SKILL.md): RAM, disk, CPU and node count.
- [qdrant-scaling](qdrant-scaling/SKILL.md): data volume, QPS and latency scaling.
- [qdrant-monitoring](qdrant-monitoring/SKILL.md): metrics, health checks and production debugging.
- [qdrant-performance-optimization](qdrant-performance-optimization/SKILL.md): search speed, memory and indexing tuning.
