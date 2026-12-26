---
name: context-status
description: Show the live token estimate, archive size, savings, recent turn IDs, and durable memory names.
disable-model-invocation: true
---

# Context status

Call `mcp__plugin_selective-context_context-lens__context_budget`.

- Report the live-token estimate and its source, context-window size, threshold, archive size, estimated trimming savings, and recent IDs.
- If compaction is recommended, or the user asks what is safe to compact, call `mcp__plugin_selective-context_context-lens__prune_suggest` and summarize the oldest safe IDs. This is advisory; never delete or rewrite the transcript.
- If no active session is known, say so and request an explicit `session_id` when needed. Do not guess another project's session.
