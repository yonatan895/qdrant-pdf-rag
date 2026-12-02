---
name: principle-encode-lessons-in-structure
description: Apply when you catch yourself writing the same instruction a second time, or notice a recurring correction. Encode the rule as a lint, test, metadata flag, runtime check or script instead of more text.
---

Read the [pinned principle](../../vendor/pstack-skills/principle-encode-lessons-in-structure/SKILL.md).
Apply these repository-specific interpretations where it differs:

- Prefer a test, a ruff rule or a `qa:context` check over prose. Root
  [AGENTS.md](../../../AGENTS.md) has a byte budget and takes only repository-wide
  policy; other rules go to the owning contract in the
  [context map](../../../docs/agent-workflow.md#context-map).
- For a mistake class with history, use [correct](../correct/SKILL.md). New
  checks, CI and instruction changes are their own PRs under the
  [process budget](../../../docs/agent-workflow.md#process-budget).
- Never edit the vendored copies under `.agents/vendor/`; change the repository
  entry point instead.
