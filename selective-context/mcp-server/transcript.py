"""Incremental, append-aware Claude Code transcript import."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from store import Store, tool_excluded
from util import stable_hash


OWN_INDEX_PREFIX = "Selective context archive:"


def _text_blocks(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
            parts.append(block["text"])
    return "\n".join(parts)


def _tool_name(store: Store, session_id: str, tool_use_id: str) -> str:
    row = store.conn.execute("SELECT tool_name FROM turns WHERE session_id=? AND tool_use_id=? AND tool_name IS NOT NULL ORDER BY id DESC LIMIT 1", (session_id, tool_use_id)).fetchone()
    return row[0] if row and row[0] else "Tool"


def _record(store: Store, event: dict[str, Any], record: dict[str, Any], mark_compaction: bool = False) -> int:
    if not isinstance(record, dict) or record.get("isMeta") is True or record.get("isVisibleInTranscriptOnly") is True:
        return 0
    session_id = str(event.get("session_id") or "")
    if not session_id:
        return 0
    kind = record.get("type")
    if kind == "summary":
        summary = record.get("summary") or record.get("content")
        if isinstance(summary, str) and summary.strip():
            store.save_summary(session_id, summary, kind="compaction", trigger=record.get("trigger"), source="transcript", mark_compaction=mark_compaction)
            return 1
        return 0
    if kind not in {"user", "assistant"}:
        return 0
    message = record.get("message")
    if not isinstance(message, dict):
        return 0
    content = message.get("content")
    uuid = str(record.get("uuid") or "") or None
    agent_id = str(record.get("agentId") or record.get("agent_id") or event.get("agent_id") or "") or None
    added = 0
    if kind == "assistant":
        text = _text_blocks(content)
        if text.strip() and not text.startswith(OWN_INDEX_PREFIX):
            store.capture_transcript_message(session_id, record, "assistant", text, uuid, agent_id)
            added += 1
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                name = str(block.get("name") or "")
                tool_id = str(block.get("id") or "")
                if not name or not tool_id or tool_excluded(name, block.get("input")):
                    continue
                store.capture_tool(event, {"tool_name": name, "tool_input": block.get("input"), "tool_use_id": tool_id, "agent_id": agent_id}, source="transcript")
                added += 1
        return added
    if kind == "user":
        text = _text_blocks(content)
        if text.strip() and not text.startswith(OWN_INDEX_PREFIX):
            store.capture_transcript_message(session_id, record, "user", text, uuid, agent_id)
            added += 1
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool_result":
                    continue
                tool_id = str(block.get("tool_use_id") or "")
                if not tool_id:
                    continue
                name = _tool_name(store, session_id, tool_id)
                if tool_excluded(name):
                    continue
                call = {"tool_name": name, "tool_input": None, "tool_use_id": tool_id, "tool_response": block.get("content"), "agent_id": agent_id}
                if block.get("is_error"):
                    call["error"] = block.get("content")
                store.capture_tool(event, call, source="transcript")
                added += 1
    return added


def sync_transcript(store: Store, event: dict[str, Any], *, max_bytes: int | None = None, mark_compaction: bool = False) -> dict[str, Any]:
    session_id = str(event.get("session_id") or "")
    path_value = event.get("transcript_path")
    if not session_id or not path_value:
        return {"available": False, "processed": 0, "warnings": 0, "complete": False}
    path = Path(str(path_value)).expanduser()
    try:
        stat = path.stat()
    except FileNotFoundError:
        return {"available": False, "processed": 0, "warnings": 0, "complete": False}
    except OSError as exc:
        raise OSError(f"Cannot stat transcript: {exc}") from exc
    session = store.session(session_id)
    if not session:
        store.register_session(event)
        session = store.session(session_id)
    inode = str(stat.st_ino)
    device = str(stat.st_dev)
    with path.open("rb") as handle:
        fingerprint = stable_hash(handle.readline(128).rstrip(b"\r\n"))
        if session["transcript_inode"] not in (None, inode) or session["transcript_device"] not in (None, device) or (session["transcript_fingerprint"] and session["transcript_fingerprint"] != fingerprint) or stat.st_size < session["transcript_offset"]:
            store.reset_checkpoint(session_id, inode, device, fingerprint)
            offset = 0
        else:
            offset = session["transcript_offset"]
        handle.seek(offset)
        processed = 0
        warnings = 0
        consumed = 0
        # The transaction batches FTS/index updates; checkpoints advance only after successful writes.
        with store.transaction():
            while True:
                line_start = handle.tell()
                line = handle.readline()
                if not line:
                    break
                if max_bytes is not None and consumed and consumed + len(line) > max_bytes:
                    handle.seek(line_start)
                    break
                consumed += len(line)
                if not line.strip():
                    offset = handle.tell()
                    continue
                try:
                    record = json.loads(line.decode("utf-8-sig"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    if not line.endswith(b"\n"):
                        # The writer may still be appending this line; archive it but do not advance yet.
                        store.capture_raw(session_id, line_start, line.decode("utf-8", "replace"))
                        warnings += 1
                        break
                    store.capture_raw(session_id, line_start, line.decode("utf-8", "replace"))
                    warnings += 1
                    offset = handle.tell()
                    continue
                processed += _record(store, event, record, mark_compaction=mark_compaction)
                offset = handle.tell()
            store.update_checkpoint(session_id, offset, inode, device, fingerprint, warnings)
    return {"available": True, "processed": processed, "warnings": warnings, "complete": offset >= stat.st_size, "offset": offset}
