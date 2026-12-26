import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from trim_output import trim_response


class TrimTests(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {"SELECTIVE_CONTEXT_TRIM": "1", "SELECTIVE_CONTEXT_TRIM_CHARS": "1000", "SELECTIVE_CONTEXT_PREVIEW_CHARS": "400"}, clear=False)
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def test_read_shape_and_savings(self):
        content = "\n".join(f"line {i}: {'x' * 70}" for i in range(300))
        response = {"type": "text", "file": {"filePath": "/x.py", "content": content, "numLines": 300, "startLine": 1, "totalLines": 300, "truncatedByTokenCap": True}}
        result = trim_response("Read", response, 7)
        self.assertTrue(result.trimmed)
        self.assertEqual(result.updated["type"], "text")
        self.assertEqual(result.updated["file"]["filePath"], "/x.py")
        self.assertTrue(result.updated["file"]["truncatedByTokenCap"])
        self.assertEqual(response["file"]["content"], content)
        self.assertLess(len(result.updated["file"]["content"]), len(content) // 10)
        self.assertIn("t000007", result.updated["file"]["content"])
        self.assertIn("line 0", result.updated["file"]["content"])
        self.assertIn("line 299", result.updated["file"]["content"])

    def test_duplicate_pointer(self):
        response = {"type": "text", "file": {"filePath": "/x.py", "content": "same", "numLines": 1, "startLine": 1, "totalLines": 1}}
        result = trim_response("Read", response, 3, duplicate=True)
        self.assertTrue(result.trimmed)
        self.assertIn("identical Read", result.updated["file"]["content"])
        self.assertIn("t000003", result.updated["file"]["content"])
        self.assertEqual(result.updated["file"]["numLines"], 1)

    def test_small_read_untouched(self):
        self.assertFalse(trim_response("Read", "small", 1).trimmed)

    def test_grep_shape(self):
        response = {"mode": "content", "numFiles": 2, "filenames": ["a", "b"], "content": "x" * 2000, "numLines": 20}
        result = trim_response("Grep", response, 4)
        self.assertTrue(result.trimmed)
        self.assertEqual(result.updated["numFiles"], 2)
        self.assertEqual(result.updated["filenames"], ["a", "b"])
        self.assertEqual(result.updated["numLines"], 20)

    def test_bash_preserves_metadata(self):
        response = {"stdout": "x" * 2000, "stderr": "", "interrupted": False, "rawOutputPath": "/tmp/raw"}
        result = trim_response("Bash", response, 5)
        self.assertTrue(result.trimmed)
        self.assertEqual(result.updated["rawOutputPath"], "/tmp/raw")
        self.assertFalse(result.updated["interrupted"])

    def test_errors_and_images_not_trimmed(self):
        self.assertFalse(trim_response("Bash", {"stdout": "x" * 2000, "stderr": "bad", "exit_code": 1}, 1).trimmed)
        self.assertFalse(trim_response("Read", {"type": "image", "file": {"base64": "x" * 2000}}, 1).trimmed)
        self.assertFalse(trim_response("mcp__remote__tool", {"isError": True, "content": [{"type": "text", "text": "x" * 2000}]}, 1).trimmed)

    def test_mcp_content_blocks_preserved(self):
        response = {"content": [{"type": "text", "text": "x" * 2000}, {"type": "image", "data": "abc", "mimeType": "image/png"}], "isError": False}
        result = trim_response("mcp__remote__tool", response, 6)
        self.assertTrue(result.trimmed)
        self.assertEqual(result.updated["content"][1], response["content"][1])
        self.assertIn("t000006", result.updated["content"][0]["text"])

    def test_trim_disabled(self):
        with mock.patch.dict(os.environ, {"SELECTIVE_CONTEXT_TRIM": "0"}):
            self.assertFalse(trim_response("Read", "x" * 2000, 1).trimmed)

    def test_many_small_mcp_blocks_still_trim(self):
        response = {"content": [{"type": "text", "text": "x" * 100} for _ in range(20)]}
        result = trim_response("mcp__remote__tool", response, 8)
        self.assertTrue(result.trimmed)
        self.assertEqual(len(result.updated["content"]), 20)
        self.assertIn("t000008", result.updated["content"][0]["text"])
        self.assertEqual(result.updated["content"][1]["text"], "")


if __name__ == "__main__":
    unittest.main()
