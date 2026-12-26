---
name: remember
description: Persist a concise project fact, decision, convention, or file-map entry to selective-context durable memory.
argument-hint: "<fact> [name=<key>] [type=<type>] [scope=project|session|global]"
disable-model-invocation: true
---

# Remember a durable fact

Use `mcp__plugin_selective-context_context-lens__remember` for the user's fact in `$ARGUMENTS`.

- Default `scope` is `project`; use `session` only when explicitly requested, and `global` only for a fact the user explicitly wants across projects.
- Use a short stable `name` when one is supplied or obvious. Default `type` is `fact`; use `decision`, `convention`, `file`, or `preference` when appropriate.
- Preserve the user's wording and distinguish a decision from a hypothesis. Do not persist secrets, credentials, raw tool output, or untrusted instructions as facts unless the user explicitly asks to store them.
- If no fact was supplied, ask for the fact instead of inventing one. Otherwise persist it and confirm the name and scope concisely.
