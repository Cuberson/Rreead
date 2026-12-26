"""SQLite/FTS5 conversation archive and durable memory (standard library only)."""

from __future__ import annotations

import fnmatch
import json
import os
import re
import sqlite3
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from util import (
    DEFAULT_HOT_TURNS,
    DEFAULT_INDEX_ENTITIES,
    DEFAULT_INDEX_TURNS,
    DEFAULT_THRESHOLD,
    DEFAULT_WINDOW,
    bounded_int,
    clean_text,
    clip,
    data_dir,
    env_bool,
    env_float,
    env_int,
    env_value,
    estimate_tokens,
    excerpt,
    json_text,
    now,
    numeric_turn_id,
    one_line,
    parse_json,
    primary_text,
    project_id,
    project_path,
    stable_hash,
    store_path,
    tool_summary,
    turn_id,
)


SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    cwd TEXT NOT NULL,
    transcript_path TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_prompt_id TEXT,
    prompt_seq INTEGER NOT NULL DEFAULT 0,
    generation INTEGER NOT NULL DEFAULT 0,
    baseline_tokens INTEGER NOT NULL DEFAULT 0,
    baseline_turn_id INTEGER NOT NULL DEFAULT 0,
    live_source TEXT NOT NULL DEFAULT 'estimated',
    context_window INTEGER NOT NULL DEFAULT 200000,
    nudge_sent INTEGER NOT NULL DEFAULT 0,
    last_compaction_at TEXT,
    last_compaction_hash TEXT,
    transcript_offset INTEGER NOT NULL DEFAULT 0,
    transcript_inode TEXT,
    transcript_device TEXT,
    transcript_fingerprint TEXT,
    transcript_warnings INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS sessions_project ON sessions(project_id, active, updated_at);

CREATE TABLE IF NOT EXISTS turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_key TEXT NOT NULL UNIQUE,
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    project_id TEXT NOT NULL,
    ts TEXT NOT NULL,
    role TEXT NOT NULL,
    tool_name TEXT,
    tool_use_id TEXT,
    agent_id TEXT,
    content_norm TEXT NOT NULL DEFAULT '',
    raw_json TEXT NOT NULL DEFAULT '{}',
    tokens INTEGER NOT NULL DEFAULT 0,
    live_tokens INTEGER NOT NULL DEFAULT 0,
    stored_tokens INTEGER NOT NULL DEFAULT 0,
    summary TEXT NOT NULL DEFAULT '',
    embedding BLOB,
    embedding_model TEXT,
    source TEXT NOT NULL,
    transcript_uuid TEXT,
    content_hash TEXT NOT NULL,
    output_hash TEXT,
    fingerprint TEXT,
    duplicate_of INTEGER REFERENCES turns(id),
    output_seen INTEGER NOT NULL DEFAULT 0,
    trimmed INTEGER NOT NULL DEFAULT 0,
    error INTEGER NOT NULL DEFAULT 0,
    generation INTEGER NOT NULL DEFAULT 0,
    prompt_group INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS turns_session ON turns(session_id, id DESC);
CREATE INDEX IF NOT EXISTS turns_tool ON turns(session_id, tool_use_id);
CREATE INDEX IF NOT EXISTS turns_fingerprint ON turns(session_id, fingerprint, id);
CREATE INDEX IF NOT EXISTS turns_hash ON turns(session_id, role, content_hash, id);
CREATE INDEX IF NOT EXISTS turns_agent ON turns(session_id, agent_id, id);

CREATE TABLE IF NOT EXISTS entities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    type TEXT NOT NULL DEFAULT 'fact',
    value TEXT NOT NULL,
    scope TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    project_id TEXT,
    session_id TEXT,
    created_at TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    UNIQUE(scope, scope_id, name COLLATE NOCASE, type COLLATE NOCASE)
);
CREATE INDEX IF NOT EXISTS entities_scope ON entities(scope, scope_id, last_seen DESC);

CREATE TABLE IF NOT EXISTS summaries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    kind TEXT NOT NULL,
    trigger TEXT,
    summary TEXT NOT NULL,
    structured_json TEXT NOT NULL DEFAULT '{}',
    content_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    turn_id INTEGER REFERENCES turns(id)
);
CREATE INDEX IF NOT EXISTS summaries_session ON summaries(session_id, id DESC);
CREATE INDEX IF NOT EXISTS summaries_hash ON summaries(session_id, kind, content_hash);

CREATE TABLE IF NOT EXISTS compaction_checkpoints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    trigger TEXT NOT NULL,
    custom_instructions TEXT,
    index_text TEXT NOT NULL,
    turn_count INTEGER NOT NULL DEFAULT 0,
    archive_tokens INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    completed_at TEXT,
    summary_id INTEGER REFERENCES summaries(id)
);
CREATE INDEX IF NOT EXISTS checkpoints_session ON compaction_checkpoints(session_id, id DESC);

CREATE TABLE IF NOT EXISTS agents (
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    agent_id TEXT NOT NULL,
    agent_type TEXT,
    started_at TEXT NOT NULL,
    stopped_at TEXT,
    PRIMARY KEY(session_id, agent_id)
);
"""

FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS turns_fts USING fts5(
    content_norm, summary, tool_name,
    content='turns', content_rowid='id', tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS turns_ai AFTER INSERT ON turns BEGIN
    INSERT INTO turns_fts(rowid, content_norm, summary, tool_name) VALUES (new.id, new.content_norm, new.summary, new.tool_name);
END;
CREATE TRIGGER IF NOT EXISTS turns_ad AFTER DELETE ON turns BEGIN
    INSERT INTO turns_fts(turns_fts, rowid, content_norm, summary, tool_name) VALUES ('delete', old.id, old.content_norm, old.summary, old.tool_name);
END;
CREATE TRIGGER IF NOT EXISTS turns_au AFTER UPDATE ON turns BEGIN
    INSERT INTO turns_fts(turns_fts, rowid, content_norm, summary, tool_name) VALUES ('delete', old.id, old.content_norm, old.summary, old.tool_name);
    INSERT INTO turns_fts(rowid, content_norm, summary, tool_name) VALUES (new.id, new.content_norm, new.summary, new.tool_name);
END;
CREATE VIRTUAL TABLE IF NOT EXISTS entities_fts USING fts5(
    name, value, type,
    content='entities', content_rowid='id', tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS entities_ai AFTER INSERT ON entities BEGIN
    INSERT INTO entities_fts(rowid, name, value, type) VALUES (new.id, new.name, new.value, new.type);
END;
CREATE TRIGGER IF NOT EXISTS entities_ad AFTER DELETE ON entities BEGIN
    INSERT INTO entities_fts(entities_fts, rowid, name, value, type) VALUES ('delete', old.id, old.name, old.value, old.type);
END;
CREATE TRIGGER IF NOT EXISTS entities_au AFTER UPDATE ON entities BEGIN
    INSERT INTO entities_fts(entities_fts, rowid, name, value, type) VALUES ('delete', old.id, old.name, old.value, old.type);
    INSERT INTO entities_fts(rowid, name, value, type) VALUES (new.id, new.name, new.value, new.type);
END;
"""


class Store:
    def __init__(self, path: str | Path | None = None, data_directory: str | Path | None = None):
        self.path = Path(path).expanduser().resolve() if path else store_path()
        root = env_value("CLAUDE_PLUGIN_ROOT")
        if root:
            try:
                self.path.relative_to(Path(root).expanduser().resolve())
            except ValueError:
                pass
            else:
                raise ValueError("selective-context refuses to write state under CLAUDE_PLUGIN_ROOT")
        self.data_directory = Path(data_directory).expanduser().resolve() if data_directory else (data_dir() if env_value("CLAUDE_PLUGIN_DATA") else self.path.parent)
        if root:
            try:
                self.data_directory.relative_to(Path(root).expanduser().resolve())
            except ValueError:
                pass
            else:
                raise ValueError("selective-context refuses to write state under CLAUDE_PLUGIN_ROOT")
        self.data_directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(self.data_directory, 0o700)
        except OSError:
            pass
        self.conn = sqlite3.connect(str(self.path), timeout=10, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout=10000")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        self._init_schema()

    def _init_schema(self) -> None:
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version < SCHEMA_VERSION:
            self.conn.executescript(SCHEMA)
            self.conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        try:
            self.conn.executescript(FTS_SCHEMA)
            self.fts_available = True
        except sqlite3.OperationalError:
            self.fts_available = False
        if not (self.data_directory / "memory.md").exists():
            self._write_memory()

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def transaction(self):
        nested = self.conn.in_transaction
        if not nested:
            self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            if not nested:
                self.conn.rollback()
            raise
        else:
            if not nested:
                self.conn.commit()

    def session(self, session_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM sessions WHERE session_id=?", (session_id,)).fetchone()
        return dict(row) if row else None

    def register_session(self, event: dict[str, Any], active: bool = True) -> dict[str, Any]:
        session_id = str(event.get("session_id") or env_value("SELECTIVE_CONTEXT_SESSION_ID") or "")
        if not session_id:
            raise ValueError("session_id is required")
        existing = self.session(session_id)
        cwd = str(event.get("cwd") or project_path())
        pid = project_id(cwd)
        if existing:
            # A session belongs to its original project; worktree subagents must not change it.
            pid = existing["project_id"]
            cwd = existing["cwd"]
        transcript = str(event.get("transcript_path") or "") or None
        timestamp = now()
        window = self._window(event)
        with self.transaction():
            self.conn.execute(
                """INSERT INTO sessions(session_id, project_id, cwd, transcript_path, active, updated_at, created_at, context_window)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(session_id) DO UPDATE SET
                     project_id=excluded.project_id, cwd=excluded.cwd,
                     transcript_path=COALESCE(excluded.transcript_path, sessions.transcript_path),
                     active=excluded.active, updated_at=excluded.updated_at,
                     context_window=CASE WHEN ? THEN excluded.context_window ELSE sessions.context_window END""",
                (session_id, pid, cwd, transcript, int(active), timestamp, timestamp, window, bool(self._reported_window(event))),
            )
        return self.session(session_id)  # type: ignore[return-value]

    @staticmethod
    def _reported_window(event: dict[str, Any]) -> int | None:
        context = event.get("context_window")
        if isinstance(context, dict):
            value = context.get("context_window_size")
        else:
            value = event.get("context_window_size")
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
        return None

    @staticmethod
    def _window(event: dict[str, Any]) -> int:
        return Store._reported_window(event) or env_int("SELECTIVE_CONTEXT_WINDOW", DEFAULT_WINDOW, 1_000, 10_000_000)

    def resolve_session(self, explicit: str | None = None, pid: str | None = None, allow_none: bool = False) -> str | None:
        explicit = explicit or env_value("SELECTIVE_CONTEXT_SESSION_ID") or env_value("CLAUDE_SESSION_ID")
        if explicit:
            return explicit
        pid = pid or project_id()
        rows = self.conn.execute(
            "SELECT session_id FROM sessions WHERE project_id=? AND active=1 ORDER BY updated_at DESC, rowid DESC", (pid,)
        ).fetchall()
        if len(rows) == 1:
            return rows[0]["session_id"]
        if len(rows) > 1:
            if allow_none:
                return None
            ids = [row["session_id"] for row in rows[:5]]
            raise ValueError("Multiple active sessions for this project; pass session_id explicitly. Active IDs: " + ", ".join(ids))
        rows = self.conn.execute(
            "SELECT session_id FROM sessions WHERE project_id=? ORDER BY updated_at DESC, rowid DESC LIMIT 2", (pid,)
        ).fetchall()
        if len(rows) == 1:
            return rows[0]["session_id"]
        if len(rows) > 1:
            # An ended session is never silently selected when several histories exist.
            if allow_none:
                return None
            raise ValueError("No active session; pass session_id explicitly to select a history for this project.")
        if allow_none:
            return None
        raise ValueError("No archived session for this project; submit a prompt in Claude Code or pass session_id explicitly.")

    def _event_key(self, session_id: str, key: str) -> str:
        return session_id + ":" + key

    def _row(self, rowid: int) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM turns WHERE id=?", (rowid,)).fetchone()
        return dict(row) if row else None

    def _turn_by_key(self, session_id: str, key: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM turns WHERE event_key=?", (self._event_key(session_id, key),)).fetchone()
        return dict(row) if row else None

    def _latest(self, session_id: str, role: str | None = None, agent_id: str | None = None) -> dict[str, Any] | None:
        sql = "SELECT * FROM turns WHERE session_id=?"
        args: list[Any] = [session_id]
        if role:
            sql += " AND role=?"
            args.append(role)
        if agent_id is not None:
            sql += " AND agent_id IS ?"
            args.append(agent_id)
        sql += " ORDER BY id DESC LIMIT 1"
        row = self.conn.execute(sql, args).fetchone()
        return dict(row) if row else None

    def _last_user_id(self, session_id: str) -> int:
        row = self.conn.execute("SELECT id FROM turns WHERE session_id=? AND role='user' AND agent_id IS NULL ORDER BY id DESC LIMIT 1", (session_id,)).fetchone()
        return row[0] if row else 0

    def capture_prompt(self, event: dict[str, Any]) -> dict[str, Any] | None:
        prompt = event.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return None
        session = self.register_session(event)
        sid = session["session_id"]
        prompt_id = event.get("prompt_id")
        content_hash = stable_hash(prompt)
        with self.transaction():
            if prompt_id:
                existing = self._turn_by_key(sid, "prompt:" + str(prompt_id))
                if existing:
                    return existing
            latest_row = self.conn.execute("SELECT * FROM turns WHERE session_id=? AND agent_id IS NULL ORDER BY id DESC LIMIT 1", (sid,)).fetchone()
            latest = dict(latest_row) if latest_row else None
            if not prompt_id and latest and latest["role"] == "user" and latest["content_hash"] == content_hash:
                return latest
            self.conn.execute("UPDATE sessions SET prompt_seq=prompt_seq+1, last_prompt_id=?, updated_at=? WHERE session_id=?", (str(prompt_id) if prompt_id else None, now(), sid))
            session = self.session(sid)  # type: ignore[assignment]
            key = "prompt:" + (str(prompt_id) if prompt_id else f"{session['prompt_seq']}:{content_hash}")
            return self._insert_turn(
                sid, key, role="user", content=prompt, raw={"prompt": prompt}, summary=clip(one_line(prompt), 180),
                source="hook", content_hash=content_hash, prompt_group=session["prompt_seq"], generation=session["generation"],
            )

    def capture_assistant(self, event: dict[str, Any], text: str | None = None, role: str = "assistant", source: str = "hook") -> dict[str, Any] | None:
        text = text if text is not None else event.get("last_assistant_message")
        if not isinstance(text, str) or not text.strip():
            return None
        session = self.register_session(event)
        sid = session["session_id"]
        agent = str(event.get("agent_id") or "") or None
        content_hash = stable_hash(text)
        with self.transaction():
            if role == "assistant" and not agent:
                last_user = self._last_user_id(sid)
                row = self.conn.execute(
                    "SELECT * FROM turns WHERE session_id=? AND role='assistant' AND agent_id IS NULL AND content_hash=? AND id>? ORDER BY id DESC LIMIT 1",
                    (sid, content_hash, last_user),
                ).fetchone()
                if row:
                    return dict(row)
            group = session["prompt_seq"]
            key = f"{role}:stop:{agent or 'main'}:{group}:{content_hash}"
            existing = self._turn_by_key(sid, key)
            if existing:
                return existing
            return self._insert_turn(
                sid, key, role=role, content=text, raw={"message": text}, summary=clip(one_line(text), 180),
                source=source, content_hash=content_hash, agent_id=agent, tool_name=event.get("agent_type") if role == "subagent" else None,
                prompt_group=group, generation=session["generation"],
            )

    @staticmethod
    def _read_fingerprint(tool_name: str, tool_input: Any, response: Any) -> str | None:
        if tool_name != "Read":
            return None
        data = tool_input if isinstance(tool_input, dict) else {}
        path = data.get("file_path") or data.get("path")
        if isinstance(response, dict):
            if response.get("type") not in (None, "text"):
                return None
            file = response.get("file")
            if isinstance(file, dict):
                path = path or file.get("filePath")
                if not isinstance(file.get("content"), str) or not file["content"]:
                    return None
                start = file.get("startLine", data.get("offset", 1))
                end = file.get("numLines", data.get("limit"))
                text = file["content"]
            elif isinstance(response.get("content"), str) and response["content"]:
                start, end, text = data.get("offset", 1), data.get("limit"), response["content"]
            else:
                return None
        elif isinstance(response, str) and response:
            start, end, text = data.get("offset", 1), data.get("limit"), response
        else:
            return None
        if not path:
            return None
        return stable_hash([str(path), str(start), str(end), text])

    def capture_tool(self, event: dict[str, Any], call: dict[str, Any] | None = None, source: str = "hook") -> dict[str, Any] | None:
        call = call or event
        name = str(call.get("tool_name") or "")
        if not name or tool_excluded(name, call.get("tool_input")):
            return None
        session = self.register_session(event)
        sid = session["session_id"]
        agent = str(event.get("agent_id") or call.get("agent_id") or "") or None
        tool_use = str(call.get("tool_use_id") or "") or None
        tool_input = call.get("tool_input")
        output_present = "tool_response" in call or "error" in call
        response = call.get("tool_response") if "tool_response" in call else call.get("error")
        error = bool(call.get("error") is not None or (isinstance(response, dict) and response.get("isError") is True))
        input_text = json_text(tool_input) if tool_input is not None else ""
        output_text = primary_text(response) if output_present else ""
        output_hash = stable_hash(output_text) if output_present else None
        fingerprint = self._read_fingerprint(name, tool_input, response) if output_present and not error and env_bool("SELECTIVE_CONTEXT_DEDUPE", True) else None
        if tool_use:
            key = f"tool:{agent or 'main'}:{tool_use}"
        else:
            key = "tool:" + stable_hash([agent, name, tool_input, response, session["prompt_seq"]])
        with self.transaction():
            existing = self._turn_by_key(sid, key)
            if not existing and tool_use:
                row = self.conn.execute("SELECT * FROM turns WHERE session_id=? AND tool_use_id=? AND agent_id IS ? ORDER BY id DESC LIMIT 1", (sid, tool_use, agent)).fetchone()
                if row:
                    existing = dict(row)
            if existing:
                old_raw = parse_json(existing["raw_json"])
                if not isinstance(old_raw, dict):
                    old_raw = {}
                if tool_input is not None and (old_raw.get("tool_input") is None or source == "hook"):
                    old_raw["tool_input"] = tool_input
                if output_present and (not existing["output_seen"] or source == "hook" or (existing["output_hash"] == stable_hash("") and bool(primary_text(response)))):
                    old_raw["tool_response"] = response
                elif "tool_response" in old_raw:
                    response = old_raw["tool_response"]
                    output_present = True
                if error:
                    old_raw["error"] = call.get("error") if call.get("error") is not None else response
                elif existing["error"]:
                    error = True
                    old_raw.setdefault("error", old_raw.get("tool_response"))
                if not output_present and old_raw.get("tool_response") is not None:
                    response = old_raw["tool_response"]
                    output_present = True
                if tool_input is None:
                    tool_input = old_raw.get("tool_input")
                input_text = json_text(tool_input) if tool_input is not None else ""
                output_text = primary_text(response) if output_present else ""
                output_hash = stable_hash(output_text) if output_present else None
                fingerprint = self._read_fingerprint(name, tool_input, response) if output_present and not error and env_bool("SELECTIVE_CONTEXT_DEDUPE", True) else None
                if existing["output_seen"] and output_present and existing["output_hash"] == output_hash and existing["source"] == "hook" and source != "hook":
                    return existing
            duplicate = None
            if fingerprint:
                row = self.conn.execute(
                    "SELECT id FROM turns WHERE session_id=? AND fingerprint=? AND duplicate_of IS NULL AND (id<>? OR ?=0) ORDER BY id ASC LIMIT 1",
                    (sid, fingerprint, existing["id"] if existing else 0, 1 if existing else 0),
                ).fetchone()
                if row:
                    duplicate = row["id"]
            summary = tool_summary(name, tool_input, response)
            content = f"Tool: {name}\nInput: {input_text}\nOutput: {output_text}".strip()
            if duplicate:
                content = f"Tool: {name}\nInput: {input_text}\nDuplicate of {turn_id(duplicate)}"
                summary = f"{summary} (duplicate of {turn_id(duplicate)})"
            raw = {"tool_input": tool_input, "tool_response": response} if output_present else {"tool_input": tool_input}
            if error:
                raw["error"] = call.get("error") if call.get("error") is not None else response
            if duplicate:
                raw = {"tool_input": tool_input, "duplicate_of": turn_id(duplicate)}
            tokens = estimate_tokens(input_text) + estimate_tokens(output_text)
            live_tokens = tokens
            stored_tokens = estimate_tokens(input_text) + (estimate_tokens(output_text) if not duplicate else 0)
            if existing:
                if existing["trimmed"] and existing["output_hash"] == output_hash:
                    live_tokens = existing["live_tokens"]
                self.conn.execute(
                    """UPDATE turns SET tool_name=?, tool_use_id=COALESCE(?,tool_use_id), content_norm=?, raw_json=?, tokens=?, live_tokens=?, stored_tokens=?, summary=?, content_hash=?, output_hash=?, fingerprint=?, duplicate_of=?, output_seen=?, error=?, source=CASE WHEN ?='hook' THEN 'hook' ELSE source END WHERE id=?""",
                    (name, tool_use, content, json_text(raw), tokens, live_tokens, stored_tokens, summary, stable_hash(content), output_hash, fingerprint, duplicate, int(output_present), int(error), source, existing["id"]),
                )
                return self._row(existing["id"])
            return self._insert_turn(
                sid, key, role="tool", content=content, raw=raw, summary=summary, source=source,
                content_hash=stable_hash(content), tool_name=name, tool_use_id=tool_use, agent_id=agent,
                output_hash=output_hash, fingerprint=fingerprint, duplicate_of=duplicate, output_seen=output_present,
                error=error, tokens=tokens, live_tokens=live_tokens, stored_tokens=stored_tokens,
                prompt_group=session["prompt_seq"], generation=session["generation"],
            )

    def mark_trimmed(self, rowid: int, model_output: Any, tool_input: Any = None) -> None:
        row = self._row(rowid)
        if not row:
            return
        input_tokens = estimate_tokens(json_text(tool_input)) if tool_input is not None else 0
        if tool_input is None:
            raw = parse_json(row["raw_json"])
            if isinstance(raw, dict):
                input_tokens = estimate_tokens(json_text(raw.get("tool_input"))) if raw.get("tool_input") is not None else 0
        live = input_tokens + estimate_tokens(primary_text(model_output))
        with self.transaction():
            self.conn.execute("UPDATE turns SET trimmed=1, live_tokens=? WHERE id=?", (live, rowid))

    def capture_transcript_message(self, session_id: str, record: dict[str, Any], role: str, text: str, transcript_uuid: str | None, agent_id: str | None = None) -> dict[str, Any] | None:
        session = self.session(session_id)
        if not session or not text.strip():
            return None
        content_hash = stable_hash(text)
        key = "transcript:" + (transcript_uuid or stable_hash([role, text, record.get("timestamp")]))
        with self.transaction():
            existing = self._turn_by_key(session_id, key)
            if existing:
                return existing
            if transcript_uuid:
                row = self.conn.execute("SELECT * FROM turns WHERE session_id=? AND transcript_uuid=?", (session_id, transcript_uuid)).fetchone()
                if row:
                    return dict(row)
            row = self.conn.execute(
                "SELECT * FROM turns WHERE session_id=? AND role=? AND agent_id IS ? AND content_hash=? AND transcript_uuid IS NULL AND source='hook' ORDER BY id ASC LIMIT 1",
                (session_id, role, agent_id, content_hash),
            ).fetchone()
            if row:
                raw = parse_json(row["raw_json"])
                if not isinstance(raw, dict):
                    raw = {"message": text}
                raw["transcript"] = record
                self.conn.execute("UPDATE turns SET transcript_uuid=?, raw_json=? WHERE id=?", (transcript_uuid, json_text(raw), row["id"]))
                return self._row(row["id"])
            return self._insert_turn(
                session_id, key, role=role, content=text, raw={"message": text, "transcript": record},
                summary=clip(one_line(text), 180), source="transcript", content_hash=content_hash,
                transcript_uuid=transcript_uuid, agent_id=agent_id, prompt_group=session["prompt_seq"], generation=session["generation"],
            )

    def capture_raw(self, session_id: str, offset: int, text: str) -> None:
        key = f"raw:{offset}:{stable_hash(text)}"
        if self._turn_by_key(session_id, key):
            return
        session = self.session(session_id)
        if not session:
            return
        self._insert_turn(session_id, key, role="transcript_raw", content=text, raw={"line": text, "offset": offset}, summary="Unparsed transcript line (archived verbatim)", source="transcript", content_hash=stable_hash(text), generation=session["generation"])

    def _insert_turn(self, session_id: str, key: str, *, role: str, content: str, raw: Any, summary: str, source: str, content_hash: str,
                     tool_name: str | None = None, tool_use_id: str | None = None, agent_id: str | None = None,
                     output_hash: str | None = None, fingerprint: str | None = None, duplicate_of: int | None = None,
                     output_seen: bool = False, error: bool = False, tokens: int | None = None, live_tokens: int | None = None,
                     stored_tokens: int | None = None, transcript_uuid: str | None = None, generation: int = 0, prompt_group: int = 0) -> dict[str, Any]:
        session = self.session(session_id)
        if not session:
            raise ValueError("session is not registered")
        content = clean_text(content)
        tokens = estimate_tokens(content) if tokens is None else tokens
        live_tokens = tokens if live_tokens is None else live_tokens
        stored_tokens = tokens if stored_tokens is None else stored_tokens
        cursor = self.conn.execute(
            """INSERT INTO turns(event_key,session_id,project_id,ts,role,tool_name,tool_use_id,agent_id,content_norm,raw_json,tokens,live_tokens,stored_tokens,summary,source,transcript_uuid,content_hash,output_hash,fingerprint,duplicate_of,output_seen,error,generation,prompt_group)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (self._event_key(session_id, key), session_id, session["project_id"], now(), role, tool_name, tool_use_id, agent_id, content, json_text(raw), tokens, live_tokens, stored_tokens, clip(summary, 240), source, transcript_uuid, content_hash, output_hash, fingerprint, duplicate_of, int(output_seen), int(error), generation, prompt_group),
        )
        return self._row(cursor.lastrowid)  # type: ignore[return-value]

    def remember(self, *, name: str | None = None, value: str | None = None, fact: str | None = None, type: str = "fact", scope: str = "project", session_id: str | None = None, pid: str | None = None) -> dict[str, Any]:
        value = value if value not in (None, "") else fact
        if not isinstance(value, str) or not value.strip():
            raise ValueError("remember requires a nonempty fact or value")
        value = clean_text(value).strip()
        if len(value) > 20_000:
            raise ValueError("A remembered fact must be at most 20,000 characters; split it into smaller facts.")
        name = one_line(name) if name else one_line(value).split(":", 1)[0]
        name = clip(name, 120, "").strip()
        if not name:
            raise ValueError("A remembered fact needs a name or nonempty text.")
        type = one_line(type or "fact")[:40] or "fact"
        scope = scope or "project"
        if scope not in {"global", "project", "session"}:
            raise ValueError("scope must be global, project, or session")
        pid = pid or project_id()
        if session_id:
            session = self.session(session_id)
            if session:
                pid = session["project_id"]
        if scope == "session":
            session_id = self.resolve_session(session_id, pid)
            if not session_id:
                raise ValueError("session scope requires an active or explicit session_id")
            scope_id = session_id
        elif scope == "project":
            scope_id = pid
        else:
            scope_id = "global"
        timestamp = now()
        with self.transaction():
            self.conn.execute(
                """INSERT INTO entities(name,type,value,scope,scope_id,project_id,session_id,created_at,last_seen)
                   VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(scope,scope_id,name,type) DO UPDATE SET value=excluded.value,last_seen=excluded.last_seen,project_id=excluded.project_id,session_id=excluded.session_id""",
                (name, type, value, scope, scope_id, pid if scope != "global" else None, session_id if scope == "session" else None, timestamp, timestamp),
            )
            row = self.conn.execute("SELECT * FROM entities WHERE scope=? AND scope_id=? AND name=? COLLATE NOCASE AND type=? COLLATE NOCASE", (scope, scope_id, name, type)).fetchone()
            self._write_memory()
        return self._entity_public(dict(row))

    def recall_entity(self, name: str = "", session_id: str | None = None, scope: str = "visible", k: int = 10) -> list[dict[str, Any]]:
        session_id = session_id or self.resolve_session(allow_none=True)
        pid = project_id()
        if session_id:
            session = self.session(session_id)
            if session:
                pid = session["project_id"]
        scope_filter, params = self._entity_scope(scope, pid, session_id)
        k = bounded_int(k, 10, 1, 50)
        name = one_line(name)
        if not name:
            rows = self.conn.execute(f"SELECT * FROM entities WHERE {scope_filter} ORDER BY last_seen DESC LIMIT ?", (*params, k)).fetchall()
            return [self._entity_public(dict(row)) for row in rows]
        rows = self.conn.execute(f"SELECT * FROM entities WHERE {scope_filter} AND name=? COLLATE NOCASE ORDER BY last_seen DESC LIMIT ?", (*params, name, k)).fetchall()
        if rows:
            return [self._entity_public(dict(row)) for row in rows]
        prefix = name.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        rows = self.conn.execute(f"SELECT * FROM entities WHERE {scope_filter} AND (lower(name) LIKE ? ESCAPE '\\' OR lower(value) LIKE ? ESCAPE '\\') ORDER BY last_seen DESC LIMIT ?", (*params, prefix + "%", "%" + prefix + "%", k)).fetchall()
        if not rows and self.fts_available:
            expression = self._fts_expression(name, "OR")
            if expression:
                try:
                    aliased = scope_filter.replace("scope_id", "e.scope_id").replace("scope=", "e.scope=")
                    rows = self.conn.execute(f"SELECT e.* FROM entities_fts JOIN entities e ON e.id=entities_fts.rowid WHERE entities_fts MATCH ? AND {aliased} ORDER BY bm25(entities_fts) LIMIT ?", (expression, *params, k)).fetchall()
                except sqlite3.OperationalError:
                    rows = []
        return [self._entity_public(dict(row)) for row in rows]

    @staticmethod
    def _entity_scope(scope: str, pid: str, session_id: str | None) -> tuple[str, list[Any]]:
        if scope == "global":
            return "(scope='global' AND scope_id='global')", []
        if scope == "project":
            return "(scope='project' AND scope_id=?)", [pid]
        if scope == "session":
            if not session_id:
                return "0", []
            return "(scope='session' AND scope_id=?)", [session_id]
        if scope != "visible":
            raise ValueError("scope must be visible, global, project, or session")
        if session_id:
            return "((scope='global' AND scope_id='global') OR (scope='project' AND scope_id=?) OR (scope='session' AND scope_id=?))", [pid, session_id]
        return "((scope='global' AND scope_id='global') OR (scope='project' AND scope_id=?))", [pid]

    @staticmethod
    def _entity_public(row: dict[str, Any]) -> dict[str, Any]:
        return {key: row[key] for key in ("name", "type", "value", "scope", "last_seen", "created_at")}

    def save_summary(self, session_id: str, summary: str, *, kind: str = "manual", trigger: str | None = None,
                     decisions: list[str] | None = None, entities: list[str] | None = None,
                     open_threads: list[str] | None = None, file_map: Any = None, source: str = "manual", mark_compaction: bool = False) -> dict[str, Any]:
        if not isinstance(summary, str) or not summary.strip():
            raise ValueError("summary must be nonempty")
        session = self.session(session_id)
        if not session:
            raise ValueError("Unknown session_id; it must be registered by a Claude Code hook.")
        summary = clean_text(summary).strip()
        structured = {"decisions": decisions or [], "entities": entities or [], "open_threads": open_threads or [], "file_map": file_map or []}
        content_hash = stable_hash([summary, structured])
        with self.transaction():
            existing = self.conn.execute("SELECT * FROM summaries WHERE session_id=? AND kind=? AND content_hash=? ORDER BY id DESC LIMIT 1", (session_id, kind, content_hash)).fetchone()
            if existing:
                result = dict(existing)
            else:
                rendered = self._render_summary(summary, structured)
                turn = self._insert_turn(
                    session_id, f"summary:{kind}:{uuid.uuid4().hex}", role="summary", content=rendered,
                    raw={"summary": summary, "structured": structured, "trigger": trigger}, summary=clip(one_line(summary), 180),
                    source=source, content_hash=content_hash, generation=session["generation"], prompt_group=session["prompt_seq"],
                )
                cursor = self.conn.execute(
                    "INSERT INTO summaries(session_id,kind,trigger,summary,structured_json,content_hash,created_at,turn_id) VALUES (?,?,?,?,?,?,?,?)",
                    (session_id, kind, trigger, summary, json_text(structured), content_hash, now(), turn["id"]),
                )
                result = dict(self.conn.execute("SELECT * FROM summaries WHERE id=?", (cursor.lastrowid,)).fetchone())
            if mark_compaction and session["last_compaction_hash"] != content_hash:
                self.conn.execute(
                    "UPDATE sessions SET generation=generation+1, baseline_tokens=?, baseline_turn_id=(SELECT COALESCE(MAX(id),0) FROM turns WHERE session_id=?), live_source='estimated', nudge_sent=0, last_compaction_at=?, last_compaction_hash=? WHERE session_id=?",
                    (estimate_tokens(summary), session_id, now(), content_hash, session_id),
                )
            if kind == "compaction":
                self.conn.execute(
                    "UPDATE compaction_checkpoints SET completed_at=?, summary_id=? WHERE id=(SELECT id FROM compaction_checkpoints WHERE session_id=? AND completed_at IS NULL ORDER BY id DESC LIMIT 1)",
                    (now(), result["id"], session_id),
                )
            self._write_memory()
        return self._summary_public(result)

    @staticmethod
    def _render_summary(summary: str, structured: dict[str, Any]) -> str:
        lines = [summary]
        for key, label in (("decisions", "Decisions"), ("entities", "Entities"), ("open_threads", "Open threads"), ("file_map", "File map")):
            value = structured.get(key)
            if value:
                lines.append(f"{label}: {json_text(value) if not isinstance(value, str) else value}")
        return "\n".join(lines)

    @staticmethod
    def _summary_public(row: dict[str, Any]) -> dict[str, Any]:
        return {"id": row["id"], "turn_id": turn_id(row["turn_id"]) if row.get("turn_id") else None, "kind": row["kind"], "trigger": row.get("trigger"), "summary": row["summary"], "structured": parse_json(row.get("structured_json")), "created_at": row["created_at"]}

    def latest_summary(self, session_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM summaries WHERE session_id=? ORDER BY id DESC LIMIT 1", (session_id,)).fetchone()
        return self._summary_public(dict(row)) if row else None

    def checkpoint(self, session_id: str, trigger: str, custom: str | None, index: str) -> dict[str, Any]:
        stats = self.stats(session_id)
        with self.transaction():
            cursor = self.conn.execute(
                "INSERT INTO compaction_checkpoints(session_id,trigger,custom_instructions,index_text,turn_count,archive_tokens,created_at) VALUES (?,?,?,?,?,?,?)",
                (session_id, trigger, custom, index, stats["turns"], stats["archive_tokens"], now()),
            )
        return {"id": cursor.lastrowid, "turns": stats["turns"], "archive_tokens": stats["archive_tokens"]}

    def report_context(self, event: dict[str, Any]) -> None:
        session_id = str(event.get("session_id") or "")
        if not session_id or not self.session(session_id):
            return
        tokens = event.get("context_tokens")
        if isinstance(tokens, int) and not isinstance(tokens, bool) and tokens >= 0:
            with self.transaction():
                self.conn.execute(
                    "UPDATE sessions SET baseline_tokens=?, baseline_turn_id=(SELECT COALESCE(MAX(id),0) FROM turns WHERE session_id=?), live_source='reported' WHERE session_id=?",
                    (tokens, session_id, session_id),
                )

    def set_active(self, session_id: str, active: bool) -> None:
        with self.transaction():
            self.conn.execute("UPDATE sessions SET active=?, updated_at=? WHERE session_id=?", (int(active), now(), session_id))

    def agent_start(self, event: dict[str, Any]) -> None:
        session = self.register_session(event)
        agent = str(event.get("agent_id") or "")
        if not agent:
            return
        with self.transaction():
            self.conn.execute(
                "INSERT INTO agents(session_id,agent_id,agent_type,started_at) VALUES (?,?,?,?) ON CONFLICT(session_id,agent_id) DO UPDATE SET agent_type=excluded.agent_type",
                (session["session_id"], agent, event.get("agent_type"), now()),
            )

    def agent_stop(self, event: dict[str, Any]) -> None:
        session = self.register_session(event)
        agent = str(event.get("agent_id") or "")
        if not agent:
            return
        with self.transaction():
            self.conn.execute("UPDATE agents SET stopped_at=? WHERE session_id=? AND agent_id=?", (now(), session["session_id"], agent))

    def update_checkpoint(self, session_id: str, offset: int, inode: str | None, device: str | None, fingerprint: str | None, warnings: int = 0) -> None:
        with self.transaction():
            self.conn.execute(
                "UPDATE sessions SET transcript_offset=MAX(transcript_offset,?), transcript_inode=?, transcript_device=?, transcript_fingerprint=?, transcript_warnings=transcript_warnings+? WHERE session_id=?",
                (offset, inode, device, fingerprint, warnings, session_id),
            )

    def reset_checkpoint(self, session_id: str, inode: str | None, device: str | None, fingerprint: str | None) -> None:
        with self.transaction():
            self.conn.execute("UPDATE sessions SET transcript_offset=0, transcript_inode=?, transcript_device=?, transcript_fingerprint=?, transcript_warnings=0 WHERE session_id=?", (inode, device, fingerprint, session_id))

    def stats(self, session_id: str) -> dict[str, Any]:
        row = self.conn.execute(
            """SELECT COUNT(*) AS turns, COALESCE(SUM(tokens),0) AS archive_tokens, COALESCE(SUM(stored_tokens),0) AS stored_tokens,
               COALESCE(SUM(CASE WHEN trimmed=1 THEN MAX(tokens-live_tokens,0) ELSE 0 END),0) AS estimated_savings_tokens,
               COALESCE(SUM(CASE WHEN trimmed=1 THEN 1 ELSE 0 END),0) AS trimmed_turns,
               COALESCE(SUM(CASE WHEN duplicate_of IS NOT NULL THEN 1 ELSE 0 END),0) AS deduplicated_turns,
               COALESCE(SUM(CASE WHEN role='tool' THEN 1 ELSE 0 END),0) AS tool_turns
               FROM turns WHERE session_id=?""", (session_id,),
        ).fetchone()
        return dict(row)

    def budget(self, session_id: str | None = None) -> dict[str, Any]:
        session_id = self.resolve_session(session_id, allow_none=True) if not session_id else session_id
        if not session_id or not self.session(session_id):
            return {"session_id": session_id, "status": "no_active_session", "live_tokens": 0, "live_tokens_source": "estimated", "window_tokens": self._window({}), "usage_percent": 0.0, "threshold_percent": int(env_float("SELECTIVE_CONTEXT_THRESHOLD", DEFAULT_THRESHOLD, 0.1, 0.95) * 100), "compaction_recommended": False, "turns": 0, "archive_tokens": 0, "stored_tokens": 0, "estimated_savings_tokens": 0, "recent": [], "entities": []}
        session = self.session(session_id)  # type: ignore[assignment]
        row = self.conn.execute(
            "SELECT COALESCE(SUM(live_tokens),0) AS live FROM turns WHERE session_id=? AND generation=? AND id>?",
            (session_id, session["generation"], session["baseline_turn_id"]),
        ).fetchone()
        live = session["baseline_tokens"] + row["live"]
        source = session["live_source"]
        if source == "reported" and row["live"]:
            source = "estimated_from_reported"
        threshold = env_float("SELECTIVE_CONTEXT_THRESHOLD", DEFAULT_THRESHOLD, 0.1, 0.95)
        stats = self.stats(session_id)
        latest = self.latest_summary(session_id)
        if latest:
            latest = {"turn_id": latest["turn_id"], "kind": latest["kind"], "created_at": latest["created_at"], "preview": clip(latest["summary"], 240)}
        entities = self.recall_entity("", session_id, "visible", 5)
        for entity in entities:
            entity["value"] = clip(entity["value"], 160)
        return {
            "session_id": session_id, "project_id": session["project_id"], "status": "active" if session["active"] else "ended",
            "live_tokens": live, "window_tokens": session["context_window"], "usage_percent": round(live / session["context_window"] * 100, 1),
            "threshold_percent": int(threshold * 100), "compaction_recommended": live >= session["context_window"] * threshold,
            "live_tokens_source": source, "archive_tokens": stats["archive_tokens"], "stored_tokens": stats["stored_tokens"],
            "estimated_savings_tokens": stats["estimated_savings_tokens"], "turns": stats["turns"], "tool_turns": stats["tool_turns"],
            "trimmed_turns": stats["trimmed_turns"], "deduplicated_turns": stats["deduplicated_turns"],
            "hot_turns": env_int("SELECTIVE_CONTEXT_HOT_TURNS", DEFAULT_HOT_TURNS, 1, 100),
            "last_compaction": session["last_compaction_at"], "latest_summary": latest,
            "recent": self.recent(session_id, 3), "entities": entities,
        }

    def should_nudge(self, session_id: str) -> bool:
        session = self.session(session_id)
        budget = self.budget(session_id)
        if not session or not budget["compaction_recommended"]:
            if session and session["nudge_sent"]:
                with self.transaction():
                    self.conn.execute("UPDATE sessions SET nudge_sent=0 WHERE session_id=?", (session_id,))
            return False
        if session["nudge_sent"]:
            return False
        with self.transaction():
            self.conn.execute("UPDATE sessions SET nudge_sent=1 WHERE session_id=?", (session_id,))
        return True

    def recent(self, session_id: str, n: int = 10, include_subagents: bool = False) -> list[dict[str, Any]]:
        n = bounded_int(n, 10, 1, 100)
        agent_filter = "" if include_subagents else "AND (agent_id IS NULL OR role='subagent')"
        rows = self.conn.execute(
            f"SELECT * FROM turns WHERE session_id=? AND role!='transcript_raw' {agent_filter} ORDER BY id DESC LIMIT ?", (session_id, n)
        ).fetchall()
        return [self._turn_public(dict(row)) for row in reversed(rows)]

    def prune(self, session_id: str, n: int = 10, hot_turns: int | None = None) -> list[dict[str, Any]]:
        hot = bounded_int(hot_turns if hot_turns is not None else env_int("SELECTIVE_CONTEXT_HOT_TURNS", DEFAULT_HOT_TURNS, 1, 100), DEFAULT_HOT_TURNS, 1, 100)
        n = bounded_int(n, 10, 1, 100)
        rows = self.conn.execute(
            """SELECT * FROM turns WHERE session_id=? AND role NOT IN ('summary','transcript_raw') AND id NOT IN
               (SELECT id FROM turns WHERE session_id=? AND (agent_id IS NULL OR role='subagent') ORDER BY id DESC LIMIT ?)
               AND (agent_id IS NULL OR role='subagent') ORDER BY id ASC LIMIT ?""", (session_id, session_id, hot, n),
        ).fetchall()
        return [{**self._turn_public(dict(row)), "safe_to_compact": True, "mirrored": True} for row in rows]

    def get_turn(self, identifier: int | str, session_id: str | None = None, offset: int = 1, limit: int | None = None,
                 max_chars: int = 24_000, raw: bool = False) -> dict[str, Any]:
        numeric = numeric_turn_id(identifier)
        if numeric:
            row = self.conn.execute("SELECT * FROM turns WHERE id=?", (numeric,)).fetchone()
        else:
            if not session_id:
                session_id = self.resolve_session(allow_none=True)
            row = self.conn.execute("SELECT * FROM turns WHERE session_id=? AND (tool_use_id=? OR event_key=?) ORDER BY id DESC LIMIT 1", (session_id, str(identifier), self._event_key(session_id or "", str(identifier)))).fetchone()
        if not row:
            raise ValueError("Turn not found: " + str(identifier))
        row = dict(row)
        if session_id and row["session_id"] != session_id:
            raise ValueError("Turn does not belong to the requested session.")
        if not session_id and row["project_id"] != project_id():
            raise ValueError("Turn belongs to another project; pass its session_id explicitly.")
        original = row
        if row["duplicate_of"]:
            original = self._row(row["duplicate_of"]) or row
        raw_data = parse_json(original["raw_json"])
        content = original["content_norm"]
        if original["role"] == "tool" and isinstance(raw_data, dict):
            content = primary_text(raw_data.get("tool_response")) if "tool_response" in raw_data else original["content_norm"]
        elif original["role"] == "summary":
            content = original["content_norm"]
        elif isinstance(raw_data, dict):
            content = raw_data.get("message") or raw_data.get("prompt") or raw_data.get("summary") or original["content_norm"]
        if not isinstance(content, str):
            content = json_text(content)
        offset = bounded_int(offset, 1, 1, 10_000_000)
        limit = bounded_int(limit, 0, 1, 100_000) if limit is not None else None
        max_chars = bounded_int(max_chars, 24_000, 1, 200_000)
        lines = content.splitlines()
        total_lines = len(lines)
        selected = lines[offset - 1:offset - 1 + limit] if limit else lines[offset - 1:]
        selected_text = "\n".join(selected)
        if not selected and offset == 1 and content:
            selected_text = content
        truncated = utf16_len(selected_text) > max_chars
        if truncated:
            selected_text = clip(selected_text, max_chars, "")
        shown_lines = len(selected_text.splitlines()) if selected_text else 0
        next_offset = offset + shown_lines if truncated or (limit and offset - 1 + limit < total_lines) else None
        result = self._turn_public(row)
        result.update({
            "content": selected_text, "offset": offset, "limit": limit, "max_chars": max_chars,
            "total_lines": total_lines, "total_chars": len(content), "truncated": truncated or bool(next_offset), "next_offset": next_offset,
            "duplicate_of": turn_id(row["duplicate_of"]) if row["duplicate_of"] else None,
        })
        if original["role"] == "tool" and isinstance(raw_data, dict):
            tool_input = raw_data.get("tool_input")
            input_text = json_text(tool_input) if tool_input is not None else ""
            result["tool_input"] = tool_input if utf16_len(input_text) <= max_chars else {"truncated": True, "preview": clip(input_text, max_chars, "")}
        if original["role"] == "summary" and isinstance(raw_data, dict):
            result["structured"] = raw_data.get("structured")
        if raw:
            raw_text = json_text(raw_data)
            result["raw"] = raw_data if utf16_len(raw_text) <= max_chars else {"truncated": True, "preview": clip(raw_text, max_chars, "")}
        return result

    def recall(self, query: str, k: int = 5, session_id: str | None = None, include_subagents: bool = False, semantic: bool | None = None) -> dict[str, Any]:
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query must be nonempty")
        session_id = self.resolve_session(session_id)
        k = bounded_int(k, 5, 1, 50)
        agent_filter = "" if include_subagents else "AND (t.agent_id IS NULL OR t.role='subagent')"
        rows: list[dict[str, Any]] = []
        fts_matches: list[dict[str, Any]] = []
        if self.fts_available:
            for mode in ("AND", "OR"):
                expression = self._fts_expression(query, mode)
                if not expression:
                    break
                try:
                    found = self.conn.execute(
                        f"""SELECT t.*, bm25(turns_fts, 1.0, 0.6, 2.0) AS rank FROM turns_fts JOIN turns t ON t.id=turns_fts.rowid
                            WHERE turns_fts MATCH ? AND t.session_id=? AND t.duplicate_of IS NULL {agent_filter}
                            ORDER BY rank ASC, t.id DESC LIMIT ?""", (expression, session_id, max(k * 3, 20)),
                    ).fetchall()
                except sqlite3.OperationalError:
                    found = []
                if found:
                    fts_matches = [dict(row) for row in found]
                    break
        if not fts_matches:
            terms = re.findall(r"[^\W_]+", query, flags=re.UNICODE)[:12]
            if terms:
                clauses = ["(lower(content_norm) LIKE ? ESCAPE '\\' OR lower(summary) LIKE ? ESCAPE '\\')" for _ in terms]
                params: list[Any] = [session_id]
                for term in terms:
                    escaped = term.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                    params.extend([f"%{escaped}%", f"%{escaped}%"])
                params.append(max(k * 3, 20))
                found = self.conn.execute(f"SELECT * FROM turns t WHERE session_id=? AND duplicate_of IS NULL {agent_filter} AND ({' OR '.join(clauses)}) ORDER BY id DESC LIMIT ?", params).fetchall()
                fts_matches = [dict(row) for row in found]
        for index, row in enumerate(fts_matches):
            result = self._turn_public(row)
            result.update({"excerpt": excerpt(row["content_norm"], query, 400), "score": round(1 / (index + 1), 4), "match_type": "fts" if self.fts_available else "keyword"})
            rows.append(result)
        semantic_status = "disabled"
        if semantic is True or (semantic is None and env_bool("SELECTIVE_CONTEXT_EMBEDDINGS", False)):
            from embeddings import get_provider
            provider, semantic_status = get_provider(force=semantic is True)
            if provider:
                rows = self._semantic_merge(session_id, query, rows, provider, k, include_subagents)
        return {"session_id": session_id, "query": query, "k": k, "results": rows[:k], "semantic_status": semantic_status, "search_backend": "fts5" if self.fts_available else "sqlite-like"}

    @staticmethod
    def _fts_expression(query: str, mode: str) -> str | None:
        terms = re.findall(r"[^\W_]+", query, flags=re.UNICODE)[:12]
        if not terms:
            return None
        stop = {"a", "an", "and", "are", "about", "did", "do", "for", "how", "i", "is", "it", "of", "on", "or", "the", "to", "was", "we", "what", "when", "where", "why"}
        filtered = [term for term in terms if term.lower() not in stop]
        if filtered:
            terms = filtered
        return f" {mode} ".join('"' + term.replace('"', '""') + '"' for term in terms)

    def _semantic_merge(self, session_id: str, query: str, lexical: list[dict[str, Any]], provider: Any, k: int, include_subagents: bool) -> list[dict[str, Any]]:
        from embeddings import cosine, pack_vector
        try:
            vector = provider.encode([query])[0]
        except Exception:
            return lexical
        candidates = env_int("SELECTIVE_CONTEXT_EMBEDDING_CANDIDATES", 100, 10, 1000)
        agent_filter = "" if include_subagents else "AND (agent_id IS NULL OR role='subagent')"
        rows = self.conn.execute(f"SELECT * FROM turns WHERE session_id=? AND duplicate_of IS NULL {agent_filter} ORDER BY id DESC LIMIT ?", (session_id, candidates)).fetchall()
        known = {item["turn_id"]: item for item in lexical}
        seen = {row["id"] for row in rows}
        lexical_ids = [numeric_turn_id(item["turn_id"]) for item in lexical]
        for row_id in lexical_ids:
            if row_id and row_id not in seen:
                row = self.conn.execute("SELECT * FROM turns WHERE id=? AND session_id=?", (row_id, session_id)).fetchone()
                if row:
                    rows.append(row)
                    seen.add(row_id)
        missing = [dict(row) for row in rows if not row["embedding"] or row["embedding_model"] != provider.model]
        for start in range(0, len(missing), 16):
            batch = missing[start:start + 16]
            try:
                vectors = provider.encode([clip(row["content_norm"], 8_000, "") for row in batch])
            except Exception:
                continue
            with self.transaction():
                for row, encoded in zip(batch, vectors):
                    blob = pack_vector(encoded)
                    row["embedding"] = blob
                    row["embedding_model"] = provider.model
                    self.conn.execute("UPDATE turns SET embedding=?, embedding_model=? WHERE id=?", (blob, provider.model, row["id"]))
        updated = {row["id"]: row for row in missing if row.get("embedding")}
        for row in rows:
            row = updated.get(row["id"], dict(row))
            blob = row.get("embedding")
            if not blob or row.get("embedding_model") != provider.model:
                continue
            score = cosine(vector, blob)
            if score < 0.15:
                continue
            item = known.get(turn_id(row["id"]))
            if item:
                item["score"] = round(item["score"] * 0.6 + score * 0.4, 4)
                item["match_type"] = "hybrid"
            else:
                item = self._turn_public(row)
                item.update({"excerpt": excerpt(row["content_norm"], query, 400), "score": round(score * 0.4, 4), "match_type": "semantic"})
                known[item["turn_id"]] = item
        return sorted(known.values(), key=lambda item: (item["score"], item["id"]), reverse=True)[:max(k * 3, 20)]

    def index(self, session_id: str) -> str:
        session = self.session(session_id)
        if not session:
            return ""
        budget = self.budget(session_id)
        recent = self.recent(session_id, env_int("SELECTIVE_CONTEXT_INDEX_TURNS", DEFAULT_INDEX_TURNS, 1, 10))
        entities = self.recall_entity("", session_id, "visible", env_int("SELECTIVE_CONTEXT_INDEX_ENTITIES", DEFAULT_INDEX_ENTITIES, 0, 10))
        labels = []
        for item in recent:
            label = item["role"]
            if item.get("tool_name"):
                label += ":" + one_line(item["tool_name"])
            labels.append(f"{label} {item['turn_id']}")
        memory = [f"{one_line(item['name'])} ({one_line(item['type'])})" for item in entities]
        parts = [f"Selective context archive: session={session_id}; mirrored={budget['turns']} turns; live≈{budget['live_tokens']}/{budget['window_tokens']} tokens ({budget['live_tokens_source']}); threshold={budget['threshold_percent']}%."]
        if labels:
            parts.append("Recent: " + ", ".join(labels) + ".")
        if memory:
            parts.append("Remembered facts: " + ", ".join(memory) + ".")
        if budget.get("latest_summary"):
            parts.append("Latest summary: " + budget["latest_summary"]["turn_id"] + ".")
        if budget["compaction_recommended"]:
            parts.append("Compaction is recommended at the configured threshold.")
        parts.append("Retrieval: recall(query), get_turn(turn_id); IDs are archive pointers.")
        return clip(" ".join(parts), 1_500)

    def _turn_public(self, row: dict[str, Any]) -> dict[str, Any]:
        return {
            "turn_id": turn_id(row["id"]), "id": row["id"], "session_id": row["session_id"], "ts": row["ts"],
            "role": row["role"], "tool_name": row.get("tool_name"), "tool_use_id": row.get("tool_use_id"),
            "agent_id": row.get("agent_id"), "summary": row.get("summary"), "tokens": row.get("tokens", 0),
            "live_tokens": row.get("live_tokens", 0), "trimmed": bool(row.get("trimmed")), "duplicate_of": turn_id(row["duplicate_of"]) if row.get("duplicate_of") else None,
            "error": bool(row.get("error")),
        }

    def _write_memory(self) -> None:
        path = self.data_directory / "memory.md"
        entities = self.conn.execute("SELECT * FROM entities ORDER BY scope, scope_id, name COLLATE NOCASE, type COLLATE NOCASE").fetchall()
        summaries = self.conn.execute("SELECT * FROM summaries s WHERE id=(SELECT MAX(id) FROM summaries WHERE session_id=s.session_id) ORDER BY session_id").fetchall()
        lines = ["# Selective Context Memory", "", "Generated from the local selective-context archive. Edit through `/selective-context:remember` or the `remember` MCP tool.", "", "## Facts", ""]
        for row in entities:
            row = dict(row)
            value = clean_text(row["value"]).replace("\n", "\n  ")
            scope = row["scope"] + (f":{row['scope_id']}" if row["scope"] != "global" else "")
            lines.append(f"- **{one_line(row['name'])}** ({one_line(row['type'])}; {scope}; updated {row['last_seen']}): {value}")
        if not entities:
            lines.append("- None recorded.")
        lines.extend(["", "## Latest session summaries", ""])
        for row in summaries:
            row = dict(row)
            lines.extend([f"### {row['session_id']} ({row['kind']})", "", clean_text(row["summary"]), ""])
            structured = parse_json(row["structured_json"])
            if isinstance(structured, dict):
                for key, label in (("decisions", "Decisions"), ("entities", "Entities"), ("open_threads", "Open threads"), ("file_map", "File map")):
                    if structured.get(key):
                        lines.append(f"- {label}: {json_text(structured[key])}")
            lines.append("")
        if not summaries:
            lines.append("- None recorded.")
        content = "\n".join(lines).rstrip() + "\n"
        self.data_directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, temp = tempfile.mkstemp(prefix=".memory-", suffix=".md", dir=self.data_directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temp, 0o600)
            os.replace(temp, path)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)


def tool_excluded(name: str, tool_input: Any = None) -> bool:
    normalized = name.replace("-", "_")
    if normalized.startswith("mcp__plugin_selective_context_context_lens__"):
        return True
    if name == "Skill" and isinstance(tool_input, dict):
        skill = str(tool_input.get("skill") or "")
        if skill.startswith("selective-context:") or skill.startswith("selective-context/"):
            return True
    patterns = [part.strip() for part in env_value("SELECTIVE_CONTEXT_EXCLUDE_TOOLS").split(",") if part.strip()]
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)


def utf16_len(value: str) -> int:
    return len(value.encode("utf-16-le", "replace")) // 2
