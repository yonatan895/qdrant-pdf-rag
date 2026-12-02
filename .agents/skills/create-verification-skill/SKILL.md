---
name: create-verification-skill
description: Generate a project verification skill that launches the stack through the task runner, runs a read-only doctor, drives features as a user would, keeps evidence and cleans up, and prove it by running it once. Use only when asked (/create-verification-skill).
---

Read the [pinned workflow](../../vendor/pstack-skills/create-verification-skill/SKILL.md).
Apply these repository-specific interpretations where it differs:

- The generated skill goes to `.agents/skills/verify-<app>/` with a
  `.claude/skills` pointer, never `.cursor/`. The context checker refuses a
  skill outside the provider allowlists, and admitting a generated skill is its
  own concern: keep the draft uncommitted until that admission is approved.
- Launch through `sh scripts/tools/run-task.sh` tasks and the
  [operating modes](../../../docs/live-stack.md#operating-modes); the doctor starts from
  `dev:doctor`. Respect the
  [verification minimums](../../../docs/live-stack.md#verification-minimums) and the
  heavy lock and memory caps in [parallel work](../../../docs/agent-workflow.md#parallel-work).
- Drive only with harnesses the repository already has (its test suites, HTTP
  clients, the console browser contracts). Upstream Playwright, Cypress, CDP or
  tmux recipes apply only where already present; no new driver dependency or
  runtime download. Never drive a private, site or live deployment.
- Evidence stays outside git. A broken checkout is a missing prerequisite to
  report, not to work around. A local simulation is a stand-in for the
  air-gapped site: list what it did not prove.
- The feature-map example describes a fictional Notes app; none of its commands,
  ports or paths exist here. The upkeep loop is
  [maintain-verification-skill](../maintain-verification-skill/SKILL.md). Only
  draft PRs.
