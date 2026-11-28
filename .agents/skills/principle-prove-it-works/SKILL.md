---
name: principle-prove-it-works
description: Apply after completing a task, before declaring done. Verify against the real artifact (run the feature, read the actual value, inspect the diff), not a proxy, a self-report or a passing compile.
---

Read the [pinned principle](../../vendor/pstack-skills/principle-prove-it-works/SKILL.md).
Apply these repository-specific interpretations where it differs:

- It is the "prove outcomes" rule of [AGENTS.md](../../../AGENTS.md): inspect stored
  content, not attribution metadata, and prove the next ordinary operation after
  a lifecycle change. The checks a change needs come from the
  [verification minimums](../../../docs/live-stack.md#verification-minimums); a skipped
  or unavailable check is not a pass.
- Scripted checks follow [test design](../../../docs/testing.md#evidence-design). A check
  that guards a confirmed risk becomes a regression test in an existing
  behavior-focused suite; turn other repeated checks into tools with
  [principle-build-the-lever](../principle-build-the-lever/SKILL.md).
- Evidence stays outside git. The PR body records tested SHA, commands, exit codes
  and counts, never manual text or secrets.
