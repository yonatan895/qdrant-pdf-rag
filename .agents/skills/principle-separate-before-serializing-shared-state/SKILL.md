---
name: principle-separate-before-serializing-shared-state
description: Apply when concurrent actors might write the same file, branch, key or state object. Give each actor its own first; serialize structurally only when one shared writer is a real invariant.
---

Read the [pinned principle](../../vendor/pstack-skills/principle-separate-before-serializing-shared-state/SKILL.md).
Apply these repository-specific interpretations where it differs:

- Concurrent agents each get their own worktree, branch and file ownership per
  [parallel work](../../../docs/agent-workflow.md#parallel-work). Never switch or
  reset a worktree another agent created.
- Shared host limits (RAM, the heavy lock, the serialized test runner) are
  real single-writer invariants; use the structural mechanisms named there.
- Product state keeps its owner's locks and identity rules: publication and
  retirement locking is in the
  [verification minimums](../../../docs/live-stack.md#verification-minimums) row for
  that lifecycle, and UUID5 chunk identity stays protected.
