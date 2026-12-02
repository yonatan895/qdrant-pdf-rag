---
name: principle-sequence-verifiable-units
description: Apply to multi-step work and to how commits and PRs are stacked. Break work into small units that each end in a checkable state, check each before the next, and deliver failing test before fix and baseline before treatment.
---

Read the [pinned principle](../../vendor/pstack-skills/principle-sequence-verifiable-units/SKILL.md).
Apply these repository-specific interpretations where it differs:

- A unit is one concern per [AGENTS.md](../../../AGENTS.md). Its check is the focused
  test or selector from the
  [verification minimums](../../../docs/live-stack.md#verification-minimums); CI owns
  the full suite.
- Failing test before fix follows [tdd](../tdd/SKILL.md); record the baseline
  before the treatment, as AGENTS.md requires.
- Every PR is a draft under the
  [branch workflow](../../../docs/agent-workflow.md#git-workflow); stacked PRs are
  batched as merge trains per [parallel work](../../../docs/agent-workflow.md#parallel-work),
  and only the maintainer merges.
