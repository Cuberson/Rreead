# selective-context

A Claude Code plugin for **selective retrieval instead of transcript re-reading**. It mirrors conversation events to local SQLite/FTS5, trims known oversized tool outputs to pointers, stores durable facts, and isolates context-heavy work in subagents.

> Claude Code still reloads the full live transcript on every turn. A plugin cannot disable that. The improvement is a leaner transcript, a recoverable external archive, and deliberate on-demand retrieval—not zero transcript loading.

## Requirements and installation

- Claude Code with plugin hooks and MCP support; Python 3.10+ available as `python3` on `PATH`.
- The core plugin uses only Python's standard library and SQLite FTS5. No pip install, model download, network service, or API key is required. If SQLite lacks FTS5, keyword fallback remains available.
- The optional `mcp` SDK and semantic model are not needed for normal use.

From this repository:

```bash
claude --plugin-dir ./selective-context
```

From the marketplace:

```text
/plugin install selective-context --marketplace Cuberson/Rreead
```

Equivalent two-step form:

```text
/plugin marketplace add Cuberson/Rreead
/plugin install selective-context@rreead
```

After edits in a running Claude Code session, run `/reload-plugins`. Use `/mcp` to confirm the `context-lens` server is connected.

## Skills

| Skill | Purpose |
| --- | --- |
| `/selective-context:remember <fact>` | Persist a concise fact or decision. Project scope is the default. |
| `/selective-context:recall <topic>` | Search durable facts and archived turns; expand only relevant IDs. |
| `/selective-context:context-status` | Show token estimate, archive size, savings, recent IDs, and memory names. |
| `/selective-context:compact-session [focus]` | Save a structured summary of decisions, entities, open threads, and file map. |
| `selective-discipline` | Model-invoked guidance for retrieval-first behavior; it can also be invoked explicitly. |

The first four skills are user-invoked to keep their descriptions out of model context until needed. The discipline skill is available for model invocation. The built-in `/compact` command remains separate; the plugin archives checkpoints and summaries around it but never rewrites the transcript.

## MCP tools

The stdio server is `context-lens`. Claude Code exposes it as `mcp__plugin_selective-context_context-lens__<tool>`.

| Tool | Key arguments | Result |
| --- | --- | --- |
| `recall` | `query`, `k=5`, optional `session_id`, `include_subagents`, `semantic` | Ranked excerpts and archive IDs. |
| `get_turn` | `turn_id` (or `id`), optional `offset=1`, `limit`, `max_chars=24000`, `raw=false` | One turn, with pagination and optional original tool response. |
| `recall_recent` | `n=10`, optional `session_id`, `include_subagents=false` | Recent metadata in chronological order. |
| `recall_entity` | `name`, optional `scope=visible`, `k=10` | Exact, prefix, or keyword matches in durable memory. Empty name lists facts. |
| `context_budget` | optional `session_id` | Live-token estimate, window, threshold, archive size, savings, recent IDs. |
| `prune_suggest` | `n=10`, `hot_turns=10` | Older mirrored turns safe to compact; advisory only. |
| `remember` | `fact` (or `value`), optional `name`, `type=fact`, `scope=project` | Writes SQLite and `memory.md`. |
| `save_summary` | `summary`, optional `decisions`, `entities`, `open_threads`, `file_map` | Archives a structured summary and mirrors it to `memory.md`. |

Archive IDs look like `t000123`. `get_turn` offsets are 1-based lines of the archived primary output; for `Read`, this is the returned file content, not necessarily the original file's absolute line numbers. `raw=true` preserves the original tool response shape when it fits `max_chars`. The tool reports `truncated` and `next_offset` when more is available.

## What is captured

- `UserPromptSubmit`: user prompts and a short declarative session index.
- `PostToolUse`: tool name, input, response, and tool-use ID. The original response is archived before any rewrite. The plugin's own MCP tools and skills are excluded to prevent recursive capture.
- `PostToolUseFailure`: tool errors are archived and never trimmed.
- `PostToolBatch`: reconciles tool events and emits one short fan-out index for batches of three or more calls.
- `Stop`: incremental transcript sync, assistant final text when available, and a non-blocking budget nudge at the threshold.
- `SessionStart`/`SessionEnd`: project/session registration, resume recovery, and final incremental sync.
- `SubagentStart`/`SubagentStop`: metadata and final subagent summaries. Internal subagent tool events are archived but hidden from default recall; opt in with `include_subagents=true`.
- `PreCompact`: full incremental transcript catch-up, a durable checkpoint, and a plain-text index. On archive failure it requests that compaction block where Claude Code supports that behavior.
- `PostCompact`: stores the actual compaction summary when the host supplies it; older hosts can recover transcript summary records at `SessionStart(compact)`.

Transcript import is append-aware and incremental. It uses a byte checkpoint plus inode/device and a stable first-line fingerprint to detect rotation. It skips internal `isMeta` records and assistant thinking blocks; malformed complete lines are archived verbatim rather than lost. The hook path never runs an embedding model or makes a network request.

## Output trimming and deduplication

Known shapes are preserved: text `Read` (including its nested `file` fields), `Grep` content, successful `Bash` stdout/stderr, and MCP text content blocks. Binary/image/notebook/PDF results, failed tools, interrupted/background Bash calls, and unknown built-in shapes are not rewritten. Binary payloads are archived raw but indexed as metadata rather than base64; unsupported large text outputs receive a short pointer.

Defaults trim outputs over 8,000 characters to a head/tail preview of about 2,400 characters plus an archive ID. Identical `Read` calls for the same path/range/content store the full response once and return a pointer on subsequent calls. Changed content is not deduplicated. The preview preserves the original shape and metadata; `Read`'s `numLines` reflects the preview, while `totalLines` remains the original value.

The hook uses `hookSpecificOutput.updatedToolOutput`, which Claude Code validates against the tool's exact output schema. If a host rejects a rewrite, it falls back to the original output; the archive and pointer remain available. Budget savings are estimates of proposed rewrites, not a claim that a host accepted every rewrite.

## State, scoping, and privacy

State is stored under `${CLAUDE_PLUGIN_DATA}` (normally `~/.claude/plugins/data/<id>/`) and survives plugin updates. The plugin refuses to write under `${CLAUDE_PLUGIN_ROOT}`. If the data variable is unavailable, it falls back to `~/.claude/plugins/data/selective-context/`.

- `store.db`: SQLite archive, FTS indexes, entities, summaries, and checkpoints.
- `memory.md`: generated durable facts and latest summaries; edit through the MCP tool or skill, not by hand.
- Archive history is session-scoped. Durable facts default to project scope; `global` is explicit and `session` is available. The MCP server uses the current project to find an active session. If several sessions are active in the same project, pass `session_id` explicitly; the prompt-time index shows it.
- The archive stores original prompts and tool output locally, including any secrets they contain. Use exclusions or disable capture in sensitive repositories. It is not encrypted by the plugin; filesystem permissions are restricted to the current user where supported.
- The plugin's own retrieval calls are excluded from capture, so fetching archived detail does not recursively archive itself.

## Configuration

Set environment variables in the shell that launches Claude Code. Defaults are shown below.

| Variable | Default | Purpose |
| --- | --- | --- |
| `SELECTIVE_CONTEXT_CAPTURE` | `1` | `0` disables automatic capture and rewriting; explicit durable memory still works. |
| `SELECTIVE_CONTEXT_TRIM` | `1` | `0` disables output rewriting but keeps archive capture. |
| `SELECTIVE_CONTEXT_DEDUPE` | `1` | `0` disables identical-read deduplication. |
| `SELECTIVE_CONTEXT_EXCLUDE_TOOLS` | empty | Comma-separated tool-name glob patterns, e.g. `Bash,Read,mcp__sensitive__*`. Excluded tools are neither archived nor trimmed. |
| `SELECTIVE_CONTEXT_TRIM_CHARS` | `8000` | Minimum primary output length for rewriting. |
| `SELECTIVE_CONTEXT_PREVIEW_CHARS` | `2400` | Maximum preview budget, including the pointer. |
| `SELECTIVE_CONTEXT_WINDOW` | `200000` | Fallback window when the host does not report one. |
| `SELECTIVE_CONTEXT_THRESHOLD` | `0.70` | Compaction nudge threshold, from `0.10` to `0.95`. |
| `SELECTIVE_CONTEXT_HOT_TURNS` | `10` | Recent turns protected by `prune_suggest`. |
| `SELECTIVE_CONTEXT_INDEX_TURNS` | `3` | Recent metadata entries in prompt-time index. |
| `SELECTIVE_CONTEXT_INDEX_ENTITIES` | `3` | Durable fact names in prompt-time index. |
| `SELECTIVE_CONTEXT_SESSION_ID` | unset | Explicit MCP session override; useful for automation or concurrent sessions. |
| `SELECTIVE_CONTEXT_PROJECT_DIR` | host project | MCP project override; normally supplied by `.mcp.json`. |
| `SELECTIVE_CONTEXT_DEBUG` | `0` | `1` logs hook failures to stderr; stdout remains protocol-safe. |

Token counts are a cheap UTF-8/4 approximation unless the host reports `context_tokens`; after a report, new turns are estimated on top of it. The plugin does not know hidden system prompts, model-specific tokenizer details, or whether a host silently rejected a rewrite. The budget is explicitly an estimate and never blocks normal stopping.

## Optional offline semantic retrieval

FTS5 keyword search is the default and needs no dependencies. To add semantic reranking:

```bash
python3 -m pip install -r selective-context/requirements-semantic.txt
```

Pre-download a Sentence Transformers model into a local directory while online, then launch Claude Code with:

```bash
export SELECTIVE_CONTEXT_EMBEDDINGS=1
export SELECTIVE_CONTEXT_EMBEDDING_MODEL=/absolute/path/to/local-model
```

The model is loaded only by an MCP `recall` request, never by a hook. Offline mode is forced; a missing dependency/model falls back to FTS5. Candidate embedding work is bounded by `SELECTIVE_CONTEXT_EMBEDDING_CANDIDATES` (default `100`); FTS results remain available across the full session archive.

The server also supports the official FastMCP SDK when installed (`python3 -m pip install -r selective-context/requirements-mcp.txt`). The bundled stdio backend is the zero-dependency fallback. Set `SELECTIVE_CONTEXT_MCP_BACKEND=stdlib` to force it, or `fastmcp` to require the SDK.

## Development

```bash
make test
make validate
make benchmark
```

`make validate` uses a global `claude` when present and otherwise invokes it through npm. The benchmark generates a synthetic 3,000-line Read and reports estimated token savings without writing state. The equivalent direct validation commands are:

```bash
npm exec --yes --package=@anthropic-ai/claude-code -- claude plugin validate ./selective-context --strict --profile directory
npm exec --yes --package=@anthropic-ai/claude-code -- claude plugin validate . --strict
```

The tests use temporary data directories and do not touch your Claude state. They cover FTS retrieval, raw output preservation, shape-safe trimming, deduplication, transcript checkpoints, compaction, memory scoping, and MCP stdio behavior.
