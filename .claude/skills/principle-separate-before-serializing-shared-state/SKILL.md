---
name: principle-separate-before-serializing-shared-state
description: Apply when concurrent actors might write the same file, branch, key or state object. Give each actor its own first; serialize structurally only when one shared writer is a real invariant.
---

Follow the repository entry point [.agents/skills/principle-separate-before-serializing-shared-state/SKILL.md](../../../.agents/skills/principle-separate-before-serializing-shared-state/SKILL.md), which owns this skill; repository contracts govern its use (see the [skill index](../../../.agents/skills/index.md)).
