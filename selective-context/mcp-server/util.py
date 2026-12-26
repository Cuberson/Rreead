"""Small, dependency-free helpers shared by hooks and the MCP server."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


DEFAULT_WINDOW = 200_000
DEFAULT_THRESHOLD = 0.70
DEFAULT_HOT_TURNS = 10
DEFAULT_INDEX_TURNS = 3
DEFAULT_INDEX_ENTITIES = 3
DEFAULT_TRIM_CHARS = 8_000
DEFAULT_PREVIEW_CHARS = 2_400


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def env_value(name: str, default: str = "") -> str:
    value = os.environ.get(name, "")
    if not value or value.startswith("${"):
        return default
    return value


def env_bool(name: str, default: bool = False) -> bool:
    value = env_value(name).strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    return default


def env_int(name: str, default: int, minimum: int = 0, maximum: int = 10_000_000) -> int:
    try:
        value = int(env_value(name, str(default)))
    except (ValueError, TypeError):
        return default
    return max(minimum, min(maximum, value))


def env_float(name: str, default: float, minimum: float = 0.0, maximum: float = 1.0) -> float:
    try:
        value = float(env_value(name, str(default)))
    except (ValueError, TypeError):
        return default
    if not math.isfinite(value):
        return default
    return max(minimum, min(maximum, value))


def data_dir() -> Path:
    value = env_value("CLAUDE_PLUGIN_DATA")
    if value:
        path = Path(value).expanduser().resolve()
    else:
        store = env_value("STORE")
        path = Path(store).expanduser().resolve().parent if store else (Path.home() / ".claude" / "plugins" / "data" / "selective-context").resolve()
    root = env_value("CLAUDE_PLUGIN_ROOT")
    if root:
        try:
            path.relative_to(Path(root).expanduser().resolve())
        except ValueError:
            pass
        else:
            raise ValueError("selective-context refuses to write state under CLAUDE_PLUGIN_ROOT")
    return path


def store_path() -> Path:
    store = env_value("STORE")
    path = Path(store).expanduser().resolve() if store else data_dir() / "store.db"
    root = env_value("CLAUDE_PLUGIN_ROOT")
    if root:
        try:
            path.relative_to(Path(root).expanduser().resolve())
        except ValueError:
            pass
        else:
            raise ValueError("selective-context refuses to write state under CLAUDE_PLUGIN_ROOT")
    return path


def project_path(cwd: str | None = None) -> str:
    configured = env_value("SELECTIVE_CONTEXT_PROJECT_DIR") or env_value("CLAUDE_PROJECT_DIR")
    candidate = cwd or configured or env_value("PWD") or os.getcwd()
    try:
        path = Path(candidate).expanduser().resolve()
    except (OSError, RuntimeError):
        path = Path.cwd().resolve()
    if not cwd and configured:
        return str(path)
    # A plugin started from a nested directory should share project-scoped memory.
    for parent in (path, *path.parents):
        if (parent / ".git").exists():
            return str(parent)
    return str(path)


def project_id(cwd: str | None = None) -> str:
    return hashlib.sha256(project_path(cwd).encode("utf-8", "replace")).hexdigest()[:16]


def stable_hash(value: Any) -> str:
    if isinstance(value, bytes):
        return hashlib.sha256(value).hexdigest()
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()


def clean_text(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    value = value.encode("utf-8", "replace").decode("utf-8")
    return "".join(char for char in value if char in "\n\t\r" or ord(char) >= 32 and ord(char) != 127)


def one_line(value: Any) -> str:
    return " ".join(clean_text(value).split())


def utf16_len(value: str) -> int:
    return len(value.encode("utf-16-le", "replace")) // 2


def clip(value: Any, limit: int, marker: str = "…") -> str:
    text = clean_text(value)
    if limit <= 0:
        return ""
    if utf16_len(text) <= limit:
        return text
    if utf16_len(marker) >= limit:
        return marker[:limit]
    remaining = limit - utf16_len(marker)
    out: list[str] = []
    used = 0
    for char in text:
        size = 2 if ord(char) > 0xFFFF else 1
        if used + size > remaining:
            break
        out.append(char)
        used += size
    return "".join(out).rstrip() + marker


def estimate_tokens(value: Any) -> int:
    if value is None:
        return 0
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    # A deliberately cheap, offline approximation; exact model usage is not exposed on every hook.
    return (len(value.encode("utf-8", "replace")) + 3) // 4


def turn_id(value: int | str) -> str:
    if isinstance(value, int):
        return f"t{value:06d}"
    if isinstance(value, str):
        if value.lower().startswith("t") and value[1:].isdigit():
            return f"t{int(value[1:]):06d}"
        if value.isdigit():
            return f"t{int(value):06d}"
    return str(value)


def numeric_turn_id(value: int | str | None) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value if value > 0 else None
    if isinstance(value, str):
        value = value.strip()
        if value.lower().startswith("t"):
            value = value[1:]
        if value.isdigit() and int(value) > 0:
            return int(value)
    return None


def json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def bounded_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (ValueError, TypeError):
        return default
    return max(minimum, min(maximum, parsed))


def parse_json(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            return value
    return value


def primary_text(response: Any) -> str:
    if isinstance(response, str):
        return response
    if isinstance(response, list):
        parts = []
        for block in response:
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                parts.append(block["text"])
            elif isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") in {"image", "audio", "resource", "resource_link"}:
                parts.append(f"[{block.get('type')} content omitted from text index]")
        return "\n".join(parts) if parts else json_text(response)
    if not isinstance(response, dict):
        return "" if response is None else json_text(response)
    if response.get("type") in {"image", "pdf", "parts", "notebook"}:
        file = response.get("file") if isinstance(response.get("file"), dict) else {}
        path = file.get("filePath") or response.get("filePath") or ""
        return f"[{response['type']} output; {path}; binary content omitted from text index]".strip()
    file = response.get("file")
    if isinstance(file, dict) and isinstance(file.get("content"), str):
        return file["content"]
    if isinstance(response.get("content"), str):
        return response["content"]
    if isinstance(response.get("content"), list):
        parts = primary_text(response["content"])
        if parts:
            return parts
    if isinstance(response.get("stdout"), str) or isinstance(response.get("stderr"), str):
        return "\n".join(value for value in (response.get("stdout"), response.get("stderr")) if isinstance(value, str) and value)
    if isinstance(response.get("message"), str):
        return response["message"]
    if isinstance(response.get("text"), str):
        return response["text"]
    return json_text(response)


def tool_summary(tool_name: str, tool_input: Any, response: Any) -> str:
    data = tool_input if isinstance(tool_input, dict) else {}
    if tool_name == "Read":
        path = data.get("file_path") or data.get("path")
        file = response.get("file", {}) if isinstance(response, dict) else {}
        path = path or (file.get("filePath") if isinstance(file, dict) else None)
        if path:
            return clip(f"Read {path}", 180)
    if tool_name == "Grep":
        pattern = data.get("pattern")
        if pattern:
            return clip(f"Grep {pattern}", 180)
    if tool_name == "Bash":
        command = data.get("command")
        if command:
            return clip(f"Bash {one_line(command)}", 180)
    return clip(f"{tool_name or 'tool'}: {one_line(primary_text(response)) or 'no text output'}", 180)


def excerpt(text: str, query: str = "", limit: int = 400) -> str:
    text = clean_text(text)
    if utf16_len(text) <= limit:
        return text
    terms = re.findall(r"[^\W_]+", query, flags=re.UNICODE)
    stop = {"a", "an", "and", "are", "about", "did", "do", "for", "how", "i", "is", "it", "of", "on", "or", "the", "to", "was", "we", "what", "when", "where", "why"}
    terms = sorted((term for term in terms if term.lower() not in stop), key=len, reverse=True) or terms
    lower = text.lower()
    positions = [lower.find(term.lower()) for term in terms if len(term) >= 2]
    positions = [position for position in positions if position >= 0]
    if not positions:
        return clip(text, limit)
    position = positions[0]
    start = max(0, position - max(30, limit // 4))
    end = min(len(text), start + limit)
    piece = text[start:end]
    return ("…" if start else "") + clip(piece, max(1, limit - (1 if start else 0)))


def safe_filename(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-._")[:80] or "session"
