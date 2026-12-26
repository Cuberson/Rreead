import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class LayoutTests(unittest.TestCase):
    def test_plugin_manifest_and_component_locations(self):
        manifest = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text())
        self.assertEqual(manifest["name"], "selective-context")
        self.assertEqual({path.name for path in (ROOT / ".claude-plugin").iterdir()}, {"plugin.json"})
        self.assertTrue((ROOT / "hooks" / "hooks.json").exists())
        self.assertTrue((ROOT / ".mcp.json").exists())
        self.assertTrue((ROOT / "skills" / "remember" / "SKILL.md").exists())

    def test_hooks_and_mcp_declaration(self):
        hooks = json.loads((ROOT / "hooks" / "hooks.json").read_text())["hooks"]
        self.assertTrue({"UserPromptSubmit", "PostToolUse", "Stop", "PreCompact", "PostCompact"}.issubset(hooks))
        servers = json.loads((ROOT / ".mcp.json").read_text())["mcpServers"]
        self.assertIn("context-lens", servers)
        self.assertEqual(servers["context-lens"]["command"], "python3")


if __name__ == "__main__":
    unittest.main()
