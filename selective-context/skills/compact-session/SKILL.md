---
name: compact-session
description: Prepare and archive a structured session summary for compaction without rewriting the transcript.
argument-hint: "[focus or custom compaction guidance]"
disable-model-invocation: true
---

# Compact selectively

Use `mcp__plugin_selective-context_context-lens__context_budget` and, only if needed, `recall_recent` or `prune_suggest` to orient yourself. Do not dump the full transcript.

Produce a concise structured summary covering:

1. Decisions and their rationale.
2. Durable entities, conventions, and constraints.
3. Open threads, blockers, and next actions.
4. File map: important paths and what they contain, with line ranges when known.
5. Relevant archive turn IDs for detail that was omitted.

Call `mcp__plugin_selective-context_context-lens__save_summary` with `summary`, `decisions`, `entities`, `open_threads`, and `file_map`. Preserve uncertainty and do not invent missing facts. Then continue from that summary and retrieve detail on demand.

This skill does not rewrite Claude Code's transcript. If the user wants Claude Code's built-in compaction too, `/compact` remains a separate user command; the plugin's PreCompact/PostCompact hooks archive the checkpoint and resulting summary when available.
