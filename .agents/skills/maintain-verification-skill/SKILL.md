---
name: maintain-verification-skill
description: Periodic pass that keeps a verification skill and its feature map honest by re-driving every feature and triaging each result as doc drift, harness gap or product gap; outcome is clean, changed or blocked. Use only when asked (/maintain-verification-skill).
---

Read the [pinned workflow](../../vendor/pstack-skills/maintain-verification-skill/SKILL.md).
Apply these repository-specific interpretations where it differs:

- The target is a skill made by
  [create-verification-skill](../create-verification-skill/SKILL.md) under
  `.agents/skills/verify-*`, never `.cursor/`. With none, stop and say so.
- Source-wave subagents are read-only and follow
  [parallel work](../../../docs/agent-workflow.md#parallel-work); the task brief sets
  their model tier. The live pass launches through `sh scripts/tools/run-task.sh`
  under the heavy lock and memory caps and the
  [verification minimums](../../../docs/live-stack.md#verification-minimums). Stop only
  what this run started; never drive a private, site or live deployment.
- No new driver dependency or runtime download. Run notes and evidence stay
  outside git.
- Product gaps go to an issue. A `changed` outcome ships one draft PR; never
  edit `.agents/vendor/` copies.
