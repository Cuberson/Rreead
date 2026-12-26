import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "mcp-server"))

from capture import handle_event
from store import Store


class HookTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.data = self.root / "data"
        self.env = mock.patch.dict(os.environ, {"CLAUDE_PLUGIN_DATA": str(self.data), "SELECTIVE_CONTEXT_PROJECT_DIR": str(self.project), "SELECTIVE_CONTEXT_TRIM_CHARS": "1000", "SELECTIVE_CONTEXT_PREVIEW_CHARS": "400", "SELECTIVE_CONTEXT_CAPTURE": "1"}, clear=False)
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def event(self, name, **extra):
        return {"hook_event_name": name, "session_id": "session", "cwd": str(self.project), **extra}

    def test_prompt_index_is_declarative_and_bounded(self):
        result = handle_event(self.event("UserPromptSubmit", prompt="hello", prompt_id="p1"))
        context = result["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Selective context archive", context)
        self.assertIn("session=session", context)
        self.assertNotIn("you must", context.lower())
        self.assertLessEqual(len(context), 1500)

    def test_post_tool_rewrite_and_archive(self):
        content = "\n".join(f"line {i}: {'x' * 70}" for i in range(100))
        response = {"type": "text", "file": {"filePath": "x.py", "content": content, "numLines": 100, "startLine": 1, "totalLines": 100}}
        result = handle_event(self.event("PostToolUse", tool_name="Read", tool_input={"file_path": "x.py"}, tool_response=response, tool_use_id="r1"))
        updated = result["hookSpecificOutput"]["updatedToolOutput"]
        self.assertEqual(updated["type"], "text")
        self.assertLess(len(updated["file"]["content"]), len(content))
        store = Store()
        row = store.recent("session")[0]
        self.assertTrue(row["trimmed"])
        self.assertEqual(store.get_turn(row["turn_id"], session_id="session", raw=True)["raw"]["tool_response"], response)
        store.close()

    def test_post_tool_batch(self):
        calls = [{"tool_name": "Read", "tool_input": {"file_path": f"{i}.py"}, "tool_response": "small", "tool_use_id": f"r{i}"} for i in range(3)]
        result = handle_event(self.event("PostToolBatch", tool_calls=calls))
        self.assertIn("3 tool results", result["hookSpecificOutput"]["additionalContext"])

    def test_precompact_plain_text_and_postcompact_summary(self):
        handle_event(self.event("UserPromptSubmit", prompt="decision", prompt_id="p1"))
        result = handle_event(self.event("PreCompact", trigger="manual", custom_instructions="keep decisions"))
        self.assertIsInstance(result, str)
        self.assertIn("Selective context archive", result)
        handle_event(self.event("PostCompact", trigger="manual", compact_summary="Decision: keep Bun."))
        store = Store()
        self.assertEqual(store.latest_summary("session")["summary"], "Decision: keep Bun.")
        self.assertIn("Decision: keep Bun", (self.data / "memory.md").read_text())
        store.close()

    def test_cli_hook_json(self):
        event = self.event("UserPromptSubmit", prompt="cli test")
        proc = subprocess.run([sys.executable, str(ROOT / "scripts" / "capture.py")], input=json.dumps(event), text=True, capture_output=True, check=True)
        self.assertEqual(proc.stderr, "")
        self.assertIn("additionalContext", json.loads(proc.stdout)["hookSpecificOutput"])

    def test_capture_disabled(self):
        with mock.patch.dict(os.environ, {"SELECTIVE_CONTEXT_CAPTURE": "0"}):
            self.assertIsNone(handle_event(self.event("UserPromptSubmit", prompt="private")))

    def test_precompact_blocks_when_explicit_transcript_missing(self):
        handle_event(self.event("UserPromptSubmit", prompt="decision", prompt_id="p1"))
        result = handle_event(self.event("PreCompact", trigger="manual", transcript_path=str(self.root / "missing.jsonl")))
        self.assertEqual(result["decision"], "block")

    def test_resume_reported_tokens_do_not_double_count_import(self):
        transcript = self.root / "resume.jsonl"
        transcript.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {"role": "user", "content": "old prompt"}}) + "\n")
        handle_event(self.event("SessionStart", source="resume", transcript_path=str(transcript), context_tokens=500))
        store = Store()
        budget = store.budget("session")
        self.assertEqual(budget["live_tokens"], 500)
        self.assertEqual(budget["live_tokens_source"], "reported")
        store.close()


if __name__ == "__main__":
    unittest.main()
