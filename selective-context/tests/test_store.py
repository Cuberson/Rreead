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
from util import project_id, turn_id


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.data = self.root / "data"
        self.env = mock.patch.dict(os.environ, {"CLAUDE_PLUGIN_DATA": str(self.data), "SELECTIVE_CONTEXT_PROJECT_DIR": str(self.project), "SELECTIVE_CONTEXT_EMBEDDINGS": "0"}, clear=False)
        self.env.start()
        self.store = Store()

    def tearDown(self):
        self.store.close()
        self.env.stop()
        self.temp.cleanup()

    def event(self, **extra):
        return {"session_id": "session-one", "cwd": str(self.project), **extra}

    def tool(self, name="Read", response=None, tool_id="tool-1", tool_input=None):
        return self.event(tool_name=name, tool_input=tool_input or {"file_path": str(self.project / "a.py")}, tool_response=response if response is not None else {"type": "text", "file": {"filePath": str(self.project / "a.py"), "content": "needle in a haystack", "numLines": 1, "startLine": 1, "totalLines": 1}}, tool_use_id=tool_id)

    def test_prompt_and_fts_recall(self):
        row = self.store.capture_prompt(self.event(prompt="Use Bun for the API", prompt_id="p1"))
        self.assertEqual(row["role"], "user")
        self.assertEqual(self.store.capture_prompt(self.event(prompt="Use Bun for the API", prompt_id="p1"))["id"], row["id"])
        result = self.store.recall("Bun", session_id="session-one")
        self.assertEqual(result["search_backend"], "fts5")
        self.assertEqual(result["results"][0]["turn_id"], turn_id(row["id"]))
        self.assertIn("Bun", result["results"][0]["excerpt"])

    def test_tool_raw_and_get_turn_pagination(self):
        content = "\n".join(f"line {i}: value {i}" for i in range(1, 101))
        response = {"type": "text", "file": {"filePath": "a.py", "content": content, "numLines": 100, "startLine": 1, "totalLines": 100}}
        row = self.store.capture_tool(self.tool(response=response))
        result = self.store.get_turn(row["id"], session_id="session-one", offset=20, limit=3, raw=True)
        self.assertEqual(result["content"], "line 20: value 20\nline 21: value 21\nline 22: value 22")
        self.assertEqual(result["raw"]["tool_response"], response)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["next_offset"], 23)

    def test_read_dedupe_stores_full_once(self):
        first = self.store.capture_tool(self.tool(tool_id="one"))
        second = self.store.capture_tool(self.tool(tool_id="two"))
        self.assertEqual(second["duplicate_of"], first["id"])
        self.assertNotIn("tool_response", json.loads(second["raw_json"]))
        self.assertEqual(self.store.get_turn(second["id"], session_id="session-one")["content"], "needle in a haystack")
        self.assertEqual(self.store.stats("session-one")["deduplicated_turns"], 1)
        self.assertEqual(len(self.store.recall("needle", session_id="session-one")["results"]), 1)

    def test_changed_read_is_not_deduplicated(self):
        first = self.store.capture_tool(self.tool(tool_id="one"))
        response = {"type": "text", "file": {"filePath": str(self.project / "a.py"), "content": "changed", "numLines": 1, "startLine": 1, "totalLines": 1}}
        second = self.store.capture_tool(self.tool(response=response, tool_id="two"))
        self.assertIsNone(second["duplicate_of"])
        self.assertNotEqual(first["id"], second["id"])

    def test_memory_scopes_and_file(self):
        self.store.register_session(self.event())
        self.store.remember(name="runtime", value="Bun", type="decision", scope="project", session_id="session-one")
        self.store.remember(name="style", value="tabs", scope="global")
        self.store.remember(name="temporary", value="debug", scope="session", session_id="session-one")
        self.assertEqual(len(self.store.recall_entity("runtime", session_id="session-one")), 1)
        self.assertEqual(len(self.store.recall_entity("style", session_id="session-one", scope="project")), 0)
        self.assertEqual(len(self.store.recall_entity("temporary", session_id="session-one", scope="session")), 1)
        memory = (self.data / "memory.md").read_text()
        self.assertIn("runtime", memory)
        self.assertIn("Bun", memory)
        self.assertIn("tabs", memory)
        self.assertIn("debug", memory)

    def test_budget_and_prune(self):
        self.store.register_session(self.event(context_window={"context_window_size": 1000}))
        for i in range(15):
            self.store.capture_prompt(self.event(prompt=f"prompt {i}", prompt_id=f"p{i}"))
        budget = self.store.budget("session-one")
        self.assertEqual(budget["window_tokens"], 1000)
        self.assertEqual(budget["turns"], 15)
        self.assertGreater(budget["live_tokens"], 0)
        prune = self.store.prune("session-one", n=20, hot_turns=10)
        self.assertEqual(len(prune), 5)
        self.assertTrue(all(item["safe_to_compact"] for item in prune))

    def test_reported_context_and_compaction_reset(self):
        self.store.register_session(self.event(context_window={"context_window_size": 1000}))
        self.store.report_context(self.event(context_tokens=750))
        self.assertTrue(self.store.budget("session-one")["compaction_recommended"])
        self.assertTrue(self.store.should_nudge("session-one"))
        self.assertFalse(self.store.should_nudge("session-one"))
        summary = self.store.save_summary("session-one", "Use Bun; tests pass.", kind="compaction", mark_compaction=True)
        budget = self.store.budget("session-one")
        self.assertFalse(budget["compaction_recommended"])
        self.assertEqual(budget["latest_summary"]["turn_id"], summary["turn_id"])
        self.assertEqual(self.store.get_turn(summary["turn_id"], session_id="session-one")["content"], "Use Bun; tests pass.")

    def test_subagent_tools_hidden_by_default(self):
        self.store.capture_tool(self.tool(tool_id="main"))
        self.store.capture_tool({**self.tool(tool_id="sub"), "agent_id": "agent-1"})
        self.assertEqual(len(self.store.recent("session-one", 10)), 1)
        self.assertEqual(len(self.store.recent("session-one", 10, include_subagents=True)), 2)

    def test_excluded_tools_not_archived(self):
        self.assertIsNone(self.store.capture_tool(self.tool(name="mcp__plugin_selective-context_context-lens__get_turn", tool_id="own")))
        self.assertIsNone(self.store.capture_tool(self.tool(name="Skill", tool_id="skill", tool_input={"skill": "selective-context:recall"})))

    def test_no_cross_project_default(self):
        self.store.register_session(self.event())
        self.store.register_session({"session_id": "other", "cwd": "/tmp/another-project"})
        self.assertEqual(self.store.resolve_session(), "session-one")
        with self.assertRaises(ValueError):
            self.store.get_turn(self.store.capture_tool(self.tool(tool_id="x"))["id"], session_id="other")

    def test_subagent_worktree_does_not_move_project(self):
        original = self.store.register_session(self.event())
        self.store.register_session({"session_id": "session-one", "cwd": "/tmp/worktree", "agent_id": "a1"})
        self.assertEqual(self.store.session("session-one")["project_id"], original["project_id"])

    def test_fts_special_characters_and_fallback(self):
        self.store.capture_prompt(self.event(prompt="needle: exact", prompt_id="p1"))
        self.assertEqual(len(self.store.recall('needle " OR *', session_id="session-one")["results"]), 1)
        self.store.fts_available = False
        self.assertEqual(self.store.recall("needle", session_id="session-one")["search_backend"], "sqlite-like")

    def test_structured_summary_retrievable(self):
        self.store.register_session(self.event())
        result = self.store.save_summary("session-one", "Summary", decisions=["Use Bun"], file_map={"src": "API"})
        turn = self.store.get_turn(result["turn_id"], session_id="session-one")
        self.assertIn("Use Bun", turn["content"])
        self.assertEqual(turn["structured"]["file_map"], {"src": "API"})

    def test_state_refuses_plugin_root(self):
        with mock.patch.dict(os.environ, {"CLAUDE_PLUGIN_ROOT": str(self.root), "CLAUDE_PLUGIN_DATA": str(self.root / "inside")}, clear=False):
            with self.assertRaises(ValueError):
                Store()

    def test_optional_semantic_fallback_and_cache(self):
        self.store.capture_prompt(self.event(prompt="conceptual memory", prompt_id="p1"))
        class Fake:
            model = "fake"
            def encode(self, texts):
                return [[1.0, 0.0] if "semantic" in text or "conceptual" in text else [0.0, 1.0] for text in texts]
        with mock.patch("embeddings.get_provider", return_value=(Fake(), "ready")):
            result = self.store.recall("semantic", session_id="session-one", semantic=True)
        self.assertEqual(result["semantic_status"], "ready")
        self.assertEqual(result["results"][0]["match_type"], "semantic")
        self.assertIsNotNone(self.store.conn.execute("SELECT embedding FROM turns WHERE session_id='session-one'").fetchone()[0])


if __name__ == "__main__":
    unittest.main()
