#!/usr/bin/env python3
"""Shape-preserving tool output compression; also the PostToolUse hook entrypoint."""

from __future__ import annotations

import copy
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp-server"))

from util import DEFAULT_PREVIEW_CHARS, DEFAULT_TRIM_CHARS, clip, env_bool, env_int, turn_id, utf16_len


class TrimResult:
    def __init__(self, updated: Any = None, trimmed: bool = False, duplicate: bool = False, pointer: str | None = None):
        self.updated = updated
        self.trimmed = trimmed
        self.duplicate = duplicate
        self.pointer = pointer


def _pointer(identifier: str, duplicate: bool = False) -> str:
    if duplicate:
        return f"[selective-context: identical Read output already archived as {identifier}; get_turn(turn_id=\"{identifier}\") retrieves it.]"
    return f"[selective-context: omitted middle; full output archived as {identifier}; get_turn(turn_id=\"{identifier}\", offset=1, limit=100) expands a range.]"


def _tail_clip(text: str, limit: int) -> str:
    out = []
    used = 0
    for char in reversed(text):
        size = 2 if ord(char) > 0xFFFF else 1
        if used + size > limit:
            break
        out.append(char)
        used += size
    return "".join(reversed(out))


def _preview(text: str, identifier: str, budget: int) -> str:
    pointer = _pointer(identifier)
    if utf16_len(pointer) >= budget:
        return clip(pointer, budget, "")
    available = budget - utf16_len(pointer) - 2
    head_budget = max(1, int(available * 0.60))
    tail_budget = max(1, available - head_budget)
    lines = text.splitlines(keepends=True)
    if not lines:
        return pointer
    head = ""
    for line in lines:
        if utf16_len(head + line) > head_budget:
            if not head:
                head = clip(line, head_budget, "")
            break
        head += line
    tail = ""
    for line in reversed(lines):
        if utf16_len(line + tail) > tail_budget:
            if not tail:
                tail = _tail_clip(line, tail_budget)
            break
        tail = line + tail
    if head and tail and head.rstrip() == tail.rstrip():
        tail = ""
    return head.rstrip("\n") + "\n" + pointer + ("\n" + tail.lstrip("\n") if tail else "")


def _read_text(response: Any) -> tuple[str | None, str | None]:
    if isinstance(response, str):
        return response, "string"
    if not isinstance(response, dict):
        return None, None
    if response.get("type") not in (None, "text"):
        return None, None
    file = response.get("file")
    if isinstance(file, dict):
        if file.get("notText"):
            return None, None
        if isinstance(file.get("content"), str):
            return file["content"], "file"
    if isinstance(response.get("content"), str):
        return response["content"], "content"
    return None, None


def _replace_read(response: Any, shape: str, text: str) -> Any:
    if shape == "string":
        return text
    updated = copy.deepcopy(response)
    if shape == "file":
        updated["file"]["content"] = text
        if isinstance(updated["file"].get("numLines"), int):
            updated["file"]["numLines"] = len(text.splitlines())
    else:
        updated["content"] = text
    return updated


def _error(response: Any) -> bool:
    if not isinstance(response, dict):
        return False
    if response.get("isError") is True or response.get("is_error") is True or response.get("error"):
        return True
    code = response.get("exit_code", response.get("exitCode", 0))
    return isinstance(code, int) and code != 0


def trim_response(tool_name: str, response: Any, identifier: int | str, duplicate: bool = False) -> TrimResult:
    if not env_bool("SELECTIVE_CONTEXT_TRIM", True) or response is None or _error(response):
        return TrimResult()
    threshold = env_int("SELECTIVE_CONTEXT_TRIM_CHARS", DEFAULT_TRIM_CHARS, 100, 1_000_000)
    preview = env_int("SELECTIVE_CONTEXT_PREVIEW_CHARS", DEFAULT_PREVIEW_CHARS, 200, 9_000)
    identifier = turn_id(identifier)
    if tool_name == "Read":
        text, shape = _read_text(response)
        if text is None or not text or not shape:
            return TrimResult()
        if not duplicate and utf16_len(text) <= threshold:
            return TrimResult()
        if duplicate:
            replacement = _pointer(identifier, duplicate=True)
        else:
            replacement = _preview(text, identifier, preview)
        return TrimResult(_replace_read(response, shape, replacement), True, duplicate, identifier)
    if tool_name == "Grep":
        if isinstance(response, str):
            text, shape = response, "string"
        elif isinstance(response, dict) and isinstance(response.get("content"), str):
            text, shape = response["content"], "content"
        else:
            return TrimResult()
        if utf16_len(text) <= threshold:
            return TrimResult()
        replacement = _preview(text, identifier, preview)
        if shape == "string":
            return TrimResult(replacement, True, False, identifier)
        updated = copy.deepcopy(response)
        updated["content"] = replacement
        return TrimResult(updated, True, False, identifier)
    if tool_name == "Bash" and isinstance(response, dict):
        if response.get("interrupted") or response.get("backgroundTaskId") or response.get("isImage"):
            return TrimResult()
        stdout = response.get("stdout")
        stderr = response.get("stderr")
        fields = [key for key, value in (("stdout", stdout), ("stderr", stderr)) if isinstance(value, str) and utf16_len(value) > threshold]
        if not fields:
            return TrimResult()
        updated = copy.deepcopy(response)
        per_field = max(200, preview // len(fields))
        for key in fields:
            updated[key] = _preview(response[key], identifier, per_field)
        return TrimResult(updated, True, False, identifier)
    if tool_name.startswith("mcp__"):
        if isinstance(response, str) and utf16_len(response) > threshold:
            return TrimResult(_preview(response, identifier, preview), True, False, identifier)
        if isinstance(response, list):
            blocks = response
        elif isinstance(response, dict) and isinstance(response.get("content"), list):
            blocks = response["content"]
        elif isinstance(response, dict) and isinstance(response.get("content"), str) and utf16_len(response["content"]) > threshold:
            updated = copy.deepcopy(response)
            updated["content"] = _preview(response["content"], identifier, preview)
            return TrimResult(updated, True, False, identifier)
        else:
            return TrimResult()
        text_blocks = [block for block in blocks if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)]
        if not text_blocks or sum(utf16_len(block["text"]) for block in text_blocks) <= threshold:
            return TrimResult()
        updated = copy.deepcopy(response)
        target = updated if isinstance(updated, list) else updated["content"]
        large_blocks = [block for block in text_blocks if utf16_len(block["text"]) > 200]
        if not large_blocks:
            first = True
            for block in target:
                if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                    block["text"] = _pointer(identifier) if first else ""
                    first = False
            return TrimResult(updated, True, False, identifier)
        max_blocks = max(1, preview // 200)
        selected = set(range(len(large_blocks)))
        if len(large_blocks) > max_blocks:
            half = max_blocks // 2
            selected = set(range(half)) | set(range(len(large_blocks) - (max_blocks - half), len(large_blocks)))
        per_block = max(200, preview // max(1, len(selected)))
        large_index = 0
        for block in target:
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str) and utf16_len(block["text"]) > 200:
                if large_index in selected:
                    block["text"] = _preview(block["text"], identifier, per_block)
                else:
                    block["text"] = ""
                large_index += 1
        remaining = sum(utf16_len(block.get("text", "")) for block in target if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str))
        if remaining > preview:
            for block in target:
                if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str) and 0 < utf16_len(block["text"]) <= 200 and "selective-context" not in block["text"]:
                    block["text"] = ""
        return TrimResult(updated, True, False, identifier)
    return TrimResult()


if __name__ == "__main__":
    from capture import main
    main()
