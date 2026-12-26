import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "mcp-server"))

from store import Store


class MCPTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.data = self.root / "data"
        self.env = mock.patch.dict(os.environ, {"CLAUDE_PLUGIN_DATA": str(self.data), "SELECTIVE_CONTEXT_PROJECT_DIR": str(self.project), "SELECTIVE_CONTEXT_MCP_BACKEND": "stdlib"}, clear=False)
        self.env.start()
        store = Store()
        store.capture_prompt({"session_id": "session", "cwd": str(self.project), "prompt": "remember the keyword needle", "prompt_id": "p1"})
        store.close()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def requests(self, requests):
        proc = subprocess.run([sys.executable, str(ROOT / "mcp-server" / "server.py")], input="\n".join(json.dumps(request) for request in requests) + "\n", text=True, capture_output=True, check=True)
        self.assertEqual(proc.stderr, "")
        return [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]

    def test_initialize_and_tools(self):
        replies = self.requests([
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25", "capabilities": {}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        ])
        self.assertEqual(len(replies), 2)
        self.assertEqual(replies[0]["result"]["serverInfo"]["name"], "context-lens")
        names = {tool["name"] for tool in replies[1]["result"]["tools"]}
        self.assertTrue({"recall", "get_turn", "recall_recent", "recall_entity", "context_budget", "prune_suggest", "remember", "save_summary"}.issubset(names))

    def test_tool_call_and_alias(self):
        replies = self.requests([
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "recall", "arguments": {"query": "needle", "session_id": "session"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_turn", "arguments": {"id": "t000001", "session_id": "session"}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "remember", "arguments": {"fact": "Use Bun", "name": "runtime", "scope": "project"}}},
        ])
        self.assertFalse(replies[0]["result"]["isError"])
        self.assertEqual(replies[0]["result"]["structuredContent"]["results"][0]["turn_id"], "t000001")
        self.assertEqual(replies[1]["result"]["structuredContent"]["content"], "remember the keyword needle")
        self.assertEqual(replies[2]["result"]["structuredContent"]["value"], "Use Bun")

    def test_tool_error_is_structured(self):
        replies = self.requests([{ "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_turn", "arguments": {}}}])
        self.assertTrue(replies[0]["result"]["isError"])
        self.assertIn("requires", replies[0]["result"]["structuredContent"]["error"])


if __name__ == "__main__":
    unittest.main()
