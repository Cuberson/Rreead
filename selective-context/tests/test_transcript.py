import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "mcp-server"))

from store import Store
from transcript import sync_transcript


class TranscriptTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.data = self.root / "data"
        self.path = self.root / "session.jsonl"
        self.env = mock.patch.dict(os.environ, {"CLAUDE_PLUGIN_DATA": str(self.data), "SELECTIVE_CONTEXT_PROJECT_DIR": str(self.project)}, clear=False)
        self.env.start()
        self.store = Store()
        self.event = {"session_id": "session", "cwd": str(self.project), "transcript_path": str(self.path)}
        self.store.register_session(self.event)

    def tearDown(self):
        self.store.close()
        self.env.stop()
        self.temp.cleanup()

    def write(self, records):
        with self.path.open("a", encoding="utf-8") as handle:
            for record in records:
                handle.write(json.dumps(record) + "\n")

    def test_incremental_append_and_checkpoint(self):
        self.write([{"type": "user", "uuid": "u1", "message": {"role": "user", "content": "first"}}])
        first = sync_transcript(self.store, self.event)
        self.assertTrue(first["complete"])
        self.assertEqual(self.store.stats("session")["turns"], 1)
        self.assertEqual(sync_transcript(self.store, self.event)["processed"], 0)
        self.write([{"type": "assistant", "uuid": "a1", "message": {"role": "assistant", "content": [{"type": "text", "text": "second"}]}}])
        self.assertEqual(sync_transcript(self.store, self.event)["processed"], 1)
        self.assertEqual(self.store.stats("session")["turns"], 2)

    def test_tool_input_and_output_merge(self):
        self.write([
            {"type": "assistant", "uuid": "a1", "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "tool-1", "name": "Read", "input": {"file_path": "x.py"}}]}},
            {"type": "user", "uuid": "u1", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tool-1", "content": "full output"}]}},
        ])
        sync_transcript(self.store, self.event)
        self.assertEqual(self.store.stats("session")["turns"], 1)
        row = self.store.recent("session")[0]
        self.assertEqual(self.store.get_turn(row["turn_id"], session_id="session")["content"], "full output")

    def test_hook_and_transcript_dedupe(self):
        self.store.capture_prompt({**self.event, "prompt": "same prompt", "prompt_id": "p1"})
        self.write([{"type": "user", "uuid": "u1", "message": {"role": "user", "content": "same prompt"}}])
        sync_transcript(self.store, self.event)
        self.assertEqual(self.store.stats("session")["turns"], 1)

    def test_thinking_and_meta_skipped(self):
        self.write([
            {"type": "assistant", "uuid": "a1", "message": {"role": "assistant", "content": [{"type": "thinking", "thinking": "private"}]}},
            {"type": "user", "uuid": "u1", "isMeta": True, "message": {"role": "user", "content": "internal"}},
        ])
        sync_transcript(self.store, self.event)
        self.assertEqual(self.store.stats("session")["turns"], 0)

    def test_malformed_line_archived(self):
        self.path.write_text("not-json\n", encoding="utf-8")
        result = sync_transcript(self.store, self.event)
        self.assertEqual(result["warnings"], 1)
        self.assertEqual(self.store.stats("session")["turns"], 1)

    def test_rotation_resets_checkpoint(self):
        self.write([{"type": "user", "uuid": "u1", "message": {"role": "user", "content": "old"}}])
        sync_transcript(self.store, self.event)
        self.path.unlink()
        self.write([{"type": "user", "uuid": "u2", "message": {"role": "user", "content": "new"}}])
        sync_transcript(self.store, self.event)
        self.assertEqual(self.store.stats("session")["turns"], 2)


if __name__ == "__main__":
    unittest.main()
