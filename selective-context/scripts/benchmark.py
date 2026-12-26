#!/usr/bin/env python3
"""Measure shape-preserving Read trimming without writing state."""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp-server"))

from trim_output import trim_response
from util import estimate_tokens


def main() -> None:
    os.environ.setdefault("SELECTIVE_CONTEXT_TRIM", "1")
    os.environ.setdefault("SELECTIVE_CONTEXT_TRIM_CHARS", "8000")
    os.environ.setdefault("SELECTIVE_CONTEXT_PREVIEW_CHARS", "2400")
    content = "\n".join(f"{i:4d}→ def example_{i}(): return 'synthetic line {i}'" for i in range(1, 3001))
    response = {"type": "text", "file": {"filePath": "synthetic.py", "content": content, "numLines": 3000, "startLine": 1, "totalLines": 3000}}
    result = trim_response("Read", response, 1)
    if not result.trimmed:
        raise SystemExit("Benchmark did not trim; check SELECTIVE_CONTEXT_TRIM settings.")
    preview = result.updated["file"]["content"]
    original_tokens = estimate_tokens(content)
    preview_tokens = estimate_tokens(preview)
    print(f"Read lines: 3000")
    print(f"Original: {len(content):,} chars / ~{original_tokens:,} tokens")
    print(f"Preview:  {len(preview):,} chars / ~{preview_tokens:,} tokens")
    print(f"Estimated savings: {(1 - preview_tokens / original_tokens) * 100:.1f}%")


if __name__ == "__main__":
    main()
