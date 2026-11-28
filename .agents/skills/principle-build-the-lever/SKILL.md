---
name: principle-build-the-lever
description: Apply to any non-trivial work (edits, migrations, analyses, checks). Build the smallest rerunnable tool that does or proves it (codemod, script, generator or delegate brief) instead of working by hand.
---

Read the [pinned principle](../../vendor/pstack-skills/principle-build-the-lever/SKILL.md).
Apply these repository-specific interpretations where it differs:

- A committed lever lives under `scripts/` or `tests/`, and any test it adds
  follows [test admission](../../../docs/testing.md#test-admission). A one-off lever
  stays in scratch outside git. A lever reused across tasks is its own concern.
- New dispatch goes through `Taskfile.yml` and `taskfiles/`, which are
  Verifier-owned paths: propose the change in the PR body for a Verifier
  decision per [acceptance](../../../docs/acceptance.md).
- Fan-out follows [parallel work](../../../docs/agent-workflow.md#parallel-work): the
  recipe and verification contract go in the delegate brief, not in a new
  repository skill. No new dependency or runtime download.
