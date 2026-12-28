"""单文件搜索和窄范围派单回归；仅临时材料，不调用模型。"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import agent_loop
import agent_state
import agents
import tools


class SearchRecoveryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        (self.root / "logs").mkdir()
        (self.root / "logs/run.err").write_text("KeyError: 'score'\n", encoding="utf-8")
        (self.root / "source.py").write_text("PRIVATE_SOURCE\n", encoding="utf-8")
        self.ctx = agent_state.start(self.root, "核验失败", "测试", 20)
        self.ctx["task"].append({"role": "Run", "question": "核验失败", "scope": "logs"})

    def test_single_file_search_returns_line_evidence(self):
        result = tools.call_tool(self.ctx, "Run", "search_text",
                                 {"path": "logs/run.err", "query": "score"})
        self.assertTrue(result["ok"], result["error"])
        self.assertEqual(result["data"]["matches"][0]["line"], 1)
        self.assertEqual(self.ctx["evidence"][result["evidence_ids"][0]],
                         {"file": "logs/run.err", "line": 1})
        self.assertFalse(result["data"]["limited"])

    def test_single_source_file_is_filtered_before_read(self):
        self.ctx["task"][-1]["scope"] = "."
        with patch("project_files.text_encoding", side_effect=AssertionError("不能读取源码")):
            result = tools.call_tool(self.ctx, "Run", "search_text",
                                     {"path": "source.py", "query": "PRIVATE_SOURCE"})
        self.assertTrue(result["ok"], result["error"])
        self.assertEqual(result["data"]["matches"], [])
        self.assertEqual(self.ctx["evidence"], {})

    def test_missing_path_is_denied_by_guard_before_dispatch(self):
        for name, args in (("search_files", {}), ("search_text", {"query": "score"}),
                           ("list_directory", {}), ("inspect_runs", {})):
            with self.subTest(tool=name):
                reason = agent_loop.guard(agents.run_agent, name, args, self.ctx)
                self.assertIn("派单范围", reason)
                self.assertIn("logs", reason)
                self.assertIn("Manager", reason)

    def test_scope_still_denies_project_search_before_business(self):
        with patch("project_files.search_text", side_effect=AssertionError("不能执行越界搜索")):
            result = tools.call_tool(self.ctx, "Run", "search_text", {"query": "score"})
        self.assertFalse(result["ok"])
        self.assertIn("派单范围", result["error"])
        self.assertEqual(self.ctx["evidence"], {})


if __name__ == "__main__":
    unittest.main()
