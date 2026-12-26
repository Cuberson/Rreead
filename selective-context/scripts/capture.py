#!/usr/bin/env python3
"""Claude Code hook entrypoint: archive events and inject tiny declarative indexes."""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp-server"))

from store import Store, tool_excluded
from transcript import sync_transcript
from util import DEFAULT_TRIM_CHARS, clip, env_bool, env_int, env_value, primary_text, turn_id, utf16_len


def _context(event_name: str, text: str) -> dict[str, Any]:
    return {"hookSpecificOutput": {"hookEventName": event_name, "additionalContext": clip(text, 1_500)}}


def _debug(message: str) -> None:
    if env_bool("SELECTIVE_CONTEXT_DEBUG", False):
        print(f"selective-context: {message}", file=sys.stderr)


def _store() -> Store:
    return Store()


def _session(event: dict[str, Any], store: Store) -> str | None:
    if not event.get("session_id") and not env_value("SELECTIVE_CONTEXT_SESSION_ID"):
        return None
    return store.register_session(event)["session_id"]


def _tool_pointer(row: dict[str, Any], name: str, duplicate: bool = False) -> str:
    identifier = turn_id(row["duplicate_of"] if duplicate and row.get("duplicate_of") else row["id"])
    suffix = " (identical Read; original archive entry)" if duplicate else ""
    return f"Selective context archive: full {name} output is stored as {identifier}{suffix}; retrieval: get_turn(turn_id=\"{identifier}\")."


def _sync(store: Store, event: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    try:
        return sync_transcript(store, event, **kwargs)
    except OSError as exc:
        _debug(str(exc))
        return {"available": False, "processed": 0, "warnings": 0, "complete": False, "error": str(exc)}


def handle_event(event: dict[str, Any]) -> dict[str, Any] | str | None:
    name = str(event.get("hook_event_name") or "")
    if not name:
        return None
    if not event.get("session_id") and env_value("SELECTIVE_CONTEXT_SESSION_ID"):
        event["session_id"] = env_value("SELECTIVE_CONTEXT_SESSION_ID")
    capture = env_bool("SELECTIVE_CONTEXT_CAPTURE", True)
    if not capture and name not in {"SessionStart", "SubagentStart", "SessionEnd"}:
        return None
    store = _store()
    try:
        session_id = _session(event, store)
        if not session_id:
            return None
        if name == "SessionStart":
            if not capture:
                return None
            source = event.get("source")
            _sync(store, event, max_bytes=env_int("SELECTIVE_CONTEXT_INITIAL_SCAN_BYTES", 2_000_000, 0, 64_000_000) or None, mark_compaction=source == "compact")
            store.report_context(event)
            if source in {"resume", "compact", "fork"} or store.stats(session_id)["turns"]:
                return _context(name, store.index(session_id))
            return None
        if name == "UserPromptSubmit":
            store.capture_prompt(event)
            return _context(name, store.index(session_id))
        if name == "PostToolUse":
            tool = str(event.get("tool_name") or "")
            if not tool or tool_excluded(tool, event.get("tool_input")):
                return None
            row = store.capture_tool(event)
            if not row:
                return None
            from trim_output import trim_response
            duplicate = bool(row.get("duplicate_of"))
            identifier = row["duplicate_of"] if duplicate else row["id"]
            result = trim_response(tool, event.get("tool_response"), identifier, duplicate=duplicate)
            if result.trimmed:
                store.mark_trimmed(row["id"], result.updated, event.get("tool_input"))
            output: dict[str, Any] = {"hookEventName": name}
            if result.trimmed:
                output["updatedToolOutput"] = result.updated
            threshold = env_int("SELECTIVE_CONTEXT_TRIM_CHARS", DEFAULT_TRIM_CHARS, 100, 1_000_000)
            large = utf16_len(primary_text(event.get("tool_response"))) > threshold
            if result.trimmed or (large and env_bool("SELECTIVE_CONTEXT_TRIM", True)):
                output["additionalContext"] = clip(_tool_pointer(row, tool, duplicate), 400)
            return {"hookSpecificOutput": output} if len(output) > 1 else None
        if name == "PostToolUseFailure":
            store.capture_tool(event, source="hook")
            return None
        if name == "PostToolBatch":
            calls = event.get("tool_calls")
            if not isinstance(calls, list):
                return None
            rows = []
            for call in calls:
                if isinstance(call, dict):
                    row = store.capture_tool(event, call, source="hook")
                    if row:
                        rows.append(row)
            if len(rows) < 3:
                return None
            counts = Counter(row["tool_name"] or "tool" for row in rows)
            labels = ", ".join(f"{tool}×{count}" for tool, count in counts.most_common(5))
            ids = ", ".join(turn_id(row["id"]) for row in rows[-5:])
            return _context(name, f"Selective context batch archive: {len(rows)} tool results ({labels}); recent IDs: {ids}.")
        if name == "Stop":
            _sync(store, event, max_bytes=env_int("SELECTIVE_CONTEXT_STOP_SCAN_BYTES", 8_000_000, 0, 128_000_000) or None)
            store.capture_assistant(event)
            store.report_context(event)
            if store.should_nudge(session_id):
                budget = store.budget(session_id)
                return {"systemMessage": f"Selective context: live transcript estimate is {budget['usage_percent']}% ({budget['live_tokens']}/{budget['window_tokens']} tokens). Compaction is recommended at {budget['threshold_percent']}%; the archive is available via context-lens."}
            return None
        if name == "PreCompact":
            sync = sync_transcript(store, event)
            index = store.index(session_id)
            store.checkpoint(session_id, str(event.get("trigger") or "auto"), event.get("custom_instructions"), index)
            if not sync.get("available"):
                if event.get("transcript_path") and store.stats(session_id)["turns"]:
                    return {"decision": "block", "reason": "Selective context could not read the transcript before compaction; the archive cannot confirm all turns.", "systemMessage": "Selective context: compaction was blocked because the transcript path was unavailable."}
                index += " Transcript path was unavailable; only hook-observed turns could be confirmed."
            elif sync.get("warnings"):
                index += f" {sync['warnings']} malformed transcript line(s) were archived verbatim."
            # PreCompact has a plain-text stdout contract; SessionStart(compact) repeats the index as additionalContext.
            return clip(index, 1_500)
        if name == "PostCompact":
            summary = event.get("compact_summary")
            if isinstance(summary, str) and summary.strip():
                store.save_summary(session_id, summary, kind="compaction", trigger=event.get("trigger"), source="hook", mark_compaction=True)
            return None
        if name == "SubagentStart":
            store.agent_start(event)
            return None
        if name == "SubagentStop":
            store.agent_stop(event)
            if capture:
                store.capture_assistant(event, role="subagent")
            return None
        if name == "SessionEnd":
            if capture:
                _sync(store, event)
            store.set_active(session_id, False)
            return None
        return None
    finally:
        store.close()


def main() -> None:
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            return
        event = json.loads(raw)
        if not isinstance(event, dict):
            return
        if not event.get("hook_event_name") and len(sys.argv) > 1:
            event["hook_event_name"] = sys.argv[1]
        result = handle_event(event)
        if isinstance(result, str):
            sys.stdout.write(result)
        elif result:
            sys.stdout.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    except Exception as exc:
        _debug(str(exc))
        try:
            event = json.loads(raw) if "raw" in locals() else {}
        except Exception:
            event = {}
        if isinstance(event, dict) and event.get("hook_event_name") == "PreCompact" and env_bool("SELECTIVE_CONTEXT_CAPTURE", True):
            sys.stdout.write(json.dumps({"decision": "block", "reason": "Selective context could not safely archive the transcript before compaction. The original transcript was not modified.", "systemMessage": "Selective context archive failed; compaction was blocked to avoid data loss."}, ensure_ascii=False, separators=(",", ":")))
        return


if __name__ == "__main__":
    main()
