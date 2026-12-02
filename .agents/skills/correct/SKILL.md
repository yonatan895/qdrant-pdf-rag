---
name: correct
description: Find the mistakes agents keep repeating in this repository and remove each class at the highest level that works (architecture, types, lint, test, docs last), proving each new check fails on a real past mistake. Use only when asked (/correct).
---

Read the [pinned workflow](../../vendor/pstack-skills/correct/SKILL.md).
Apply these repository-specific interpretations where it differs:

- Mine git history, reverts, PR review comments and issues with `gh` (including
  the parking-lot issue named in [AGENTS.md](../../../AGENTS.md)) and owner docs from the
  [context map](../../../docs/agent-workflow.md#context-map). Session transcripts are
  under `~/.claude/projects/`; read only this repository's.
- Do not write a rule table into root AGENTS.md; it has a byte budget. List each
  rule with its enforcing check in the PR body.
- One mistake class per PR. CI, Verifier-path and instruction changes are their
  own PRs under the [process budget](../../../docs/agent-workflow.md#process-budget);
  `Taskfile.yml` and `taskfiles/` changes need a Verifier decision per
  [acceptance](../../../docs/acceptance.md).
- Prove each check fails on the real past mistake (the historical commit or a
  minimal fixture) per [test admission](../../../docs/testing.md#test-admission).
  Default, constant and identity changes need their own approved concern.
- Exception approval comes from the maintainer only; agents never approve.
  Lint and test lanes are listed by `sh scripts/tools/run-task.sh --list`.
