"""155 行合成 R 脚本：整文件输出、续读、版本隔离与拒绝后成果保留。"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openai.types.chat import ChatCompletionMessage

import agent_loop
import agent_state
import agents
import deliveries
import model_messages
import report
import tools


class ScriptReadingTests(unittest.TestCase):
    def setUp(self):
        backend = patch("r_backend.executable", return_value=None)
        backend.start()
        self.addCleanup(backend.stop)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.script = self.root / "analysis.R"
        lines = [f"# synthetic line {number}" for number in range(1, 156)]
        lines[0] = "x <- data.frame(value=1)"
        lines[19] = "# PRIVATE_SOURCE_MARKER"
        lines[94] = 'ggsave("figure.png")'
        lines[149] = 'write.csv(x, "result.csv")'
        self.script.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.ctx = agent_state.start(self.root, "这个脚本会生成哪些文件？", "测试", 20)
        self.assign()
        for target in ("model.read_settings", "subprocess.run"):
            block = patch(target, side_effect=AssertionError("不能读取配置、联网或执行科研脚本"))
            block.start()
            self.addCleanup(block.stop)

    def assign(self, mode="whole"):
        self.ctx["assignment_start"] = len(self.ctx["observations"])
        self.ctx["task"].append({"role": "Code", "question": "检查脚本", "scope": ".", "read_mode": mode})
        self.ctx["active_agent"] = "Code"

    def call(self, name, args):
        result = tools.call_tool(self.ctx, "Code", name, args)
        self.assertTrue(result["ok"], result["error"])
        return result

    def test_full_local_scan_returns_late_outputs_and_exact_line_evidence(self):
        result = self.call("inspect_script", {"script": "analysis.R"})
        data = result["data"]
        self.assertEqual(data["coverage"]["total_lines"], 155)
        self.assertTrue(data["coverage"]["complete"])
        self.assertEqual([(row["path"], row["line"]) for row in data["outputs"]],
                         [("figure.png", 95), ("result.csv", 150)])
        for output in data["outputs"]:
            self.assertTrue(output["evidence_ids"])
            for key in output["evidence_ids"]:
                self.assertEqual(self.ctx["evidence"][key]["line"], output["line"])
                self.assertEqual(self.ctx["evidence"][key]["version"], self.ctx["reading"]["analysis.R"]["version"])
        text = report.complete_answer(self.ctx)
        self.assertIn("figure.png", text)
        self.assertIn("result.csv", text)
        self.assertIn("实际生成情况未核验", text)
        self.assertNotIn("PRIVATE_SOURCE_MARKER", text)

    def test_static_question_only_uses_manager_and_code_and_returns_output_table(self):
        calls = []
        def choose(agent, history, ctx):
            calls.append(agent.name)
            if len(calls) == 1:
                return "transfer_to_code", {"question": "整份脚本声明的结果文件", "scope": ".", "read_mode": "whole"}
            if len(calls) == 2:
                return "inspect_script", {"script": "analysis.R"}
            if len(calls) == 3:
                return "transfer_to_manager", {"summary": "已扫描完整脚本，取得声明输出", "gaps": [],
                    "evidence_ids": ctx["observations"][-1]["result"]["evidence_ids"]}
            message = json.dumps(model_messages.prepare(history, ctx), ensure_ascii=False)
            self.assertIn("figure.png", message)
            self.assertIn("result.csv", message)
            self.assertNotIn("PRIVATE_SOURCE_MARKER", message)
            return ChatCompletionMessage(role="assistant", content="以下是静态声明的输出，实际生成未核验。")
        ctx = agent_loop.run(self.root, "这个脚本会生成哪些文件？", choose)
        self.assertEqual(calls, ["Manager", "Code", "Code", "Manager"])
        self.assertIn("figure.png · 第 95 行", ctx["answer"])
        self.assertIn("result.csv · 第 150 行", ctx["answer"])
        self.assertFalse(ctx["runs"] or ctx["trace"])

    def test_reassignment_continues_at_41_even_when_model_requests_start_1(self):
        step = 0
        def choose(agent, history, ctx):
            nonlocal step
            step += 1
            if step in (1, 4):
                return "transfer_to_code", {"question": "继续检查整份脚本", "scope": "."}
            if step in (2, 5):
                if step == 5:
                    self.assertEqual(ctx["reading"]["analysis.R"]["next_start"], 41)
                    prepared = "\n".join(message.get("content", "") for message in model_messages.prepare(history, ctx))
                    self.assertIn('"next_start": 41', prepared)
                return "read_file", {"path": "analysis.R", "start": 1, "count": 40 if step == 2 else 30}
            if step in (3, 6):
                return "transfer_to_manager", {"summary": "仅检查部分源码", "gaps": ["文件末尾尚未检查"],
                    "evidence_ids": ctx["observations"][-1]["result"]["evidence_ids"]}
            return ChatCompletionMessage(role="assistant", content="部分源码已检查，暂不能给完整输出清单。")
        with patch("scripts.parse_r", side_effect=AssertionError("分页场景不强制整文件解析")):
            ctx = agent_loop.run(self.root, "检查整个脚本", choose)
        pages = [obs["result"]["data"] for obs in ctx["observations"] if obs["tool"] == "read_file"]
        self.assertEqual(pages[1]["read_start"], 41)
        self.assertEqual(pages[1]["lines"][0]["line"], 41)
        self.assertEqual(ctx["reading"]["analysis.R"]["ranges"], [[1, 70]])
        self.assertEqual(ctx["reading"]["analysis.R"]["next_start"], 71)
        self.assertFalse(ctx["reading"]["analysis.R"]["complete"])
        self.assertEqual(ctx["code"][0]["status"], "partial")
        self.assertIn("未完整", ctx["answer"])
        self.assertIn("未完成", ctx["stop"])

    def test_reading_new_lines_counts_as_progress_and_does_not_immediately_summarize(self):
        count = 0
        def choose(agent, history, ctx):
            nonlocal count
            if agent.name == "Manager":
                if not ctx["task"]:
                    return "transfer_to_code", {"question": "整文件检查", "scope": "."}
                return ChatCompletionMessage(role="assistant", content="尚有未读范围。")
            count += 1
            if count == 1:
                return "list_directory", {}
            if count == 2:
                return "read_file", {"path": "analysis.R", "count": 40}
            if count == 3:
                self.assertFalse(ctx["summarizing"])
                self.assertIn("read_file", [fn.__name__ for fn in agent.functions])
                return "read_file", {"path": "analysis.R", "count": 40}
            return "transfer_to_manager", {"summary": "仅部分阅读", "gaps": ["还有未读范围"],
                "evidence_ids": ctx["observations"][-1]["result"]["evidence_ids"]}
        ctx = agent_loop.run(self.root, "检查脚本", choose)
        self.assertEqual(ctx["reading"]["analysis.R"]["ranges"], [[1, 80]])

    def test_same_size_edit_with_restored_timestamp_invalidates_progress(self):
        first = self.call("read_file", {"path": "analysis.R", "count": 40})
        version = self.ctx["reading"]["analysis.R"]["version"]
        old_stat = self.script.stat()
        self.script.write_bytes(self.script.read_bytes().replace(b"x <-", b"y <-", 1))
        os.utime(self.script, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
        self.assign()
        result = self.call("read_file", {"path": "analysis.R", "start": 1, "count": 10})
        self.assertEqual(result["data"]["read_start"], 1)
        self.assertNotEqual(version, self.ctx["reading"]["analysis.R"]["version"])
        self.assertEqual(self.ctx["reading"]["analysis.R"]["ranges"], [[1, 10]])
        self.assertFalse(set(first["evidence_ids"]).intersection(deliveries.owned_ids(self.ctx, "Code")))

    def test_changed_file_does_not_reuse_old_outputs_or_current_findings(self):
        self.call("inspect_script", {"script": "analysis.R"})
        self.script.write_text(self.script.read_text(encoding="utf-8").replace("figure.png", "updated.png"), encoding="utf-8")
        self.call("read_file", {"path": "analysis.R", "count": 10})
        self.assertEqual(self.ctx["reading"]["analysis.R"]["outputs"], [])
        self.assertFalse(deliveries.current(self.ctx, "Code"))
        self.assertNotIn("figure.png", report.code_summary(self.ctx))

    def test_rejected_submission_keeps_verified_tool_outputs_for_manager(self):
        calls, events = [], []
        def choose(agent, history, ctx):
            calls.append(agent.name)
            number = len(calls)
            if number == 1:
                return "transfer_to_code", {"question": "声明输出", "scope": "."}
            if number == 2:
                return "inspect_script", {"script": "analysis.R"}
            if number in (3, 4):
                return "search_files", {"name": str(number)}
            if number == 5:
                self.assertTrue(ctx["summarizing"])
                ids = ctx["observations"][0]["result"]["evidence_ids"]
                return "transfer_to_manager", {"summary": "不合规的提交", "gaps": [], "evidence_ids": ids,
                    "findings": [{"kind": "execution_record", "conclusion": "企图越权认定运行", "evidence_ids": ids}]}
            self.assertEqual(agent.name, "Manager")
            self.assertTrue(ctx["code"][0]["coverage"][0]["outputs"])
            return ChatCompletionMessage(role="assistant", content="模型提交失败，以下保留工具提取的声明输出。")
        ctx = agent_loop.run(self.root, "输出文件", choose, on_event=events.append)
        self.assertIn("figure.png", ctx["answer"])
        self.assertIn("result.csv", ctx["answer"])
        self.assertIn("实际生成情况未核验", ctx["answer"])
        rejected = [event for event in events if "调用被拒绝" in event["summary"]]
        self.assertTrue(any("成果类型超出本岗职责" in event["summary"] for event in rejected))
        returned = [event for event in events if event["action"] == "handoff" and event["target"] == "Manager"]
        self.assertEqual(returned[0]["delivery_status"], "partial")

    def test_partial_file_cannot_be_submitted_as_complete_without_gap(self):
        result = self.call("read_file", {"path": "analysis.R", "count": 40})
        reason = agent_loop.guard(agents.code_agent, "transfer_to_manager", {
            "summary": "声称完整", "evidence_ids": result["evidence_ids"], "gaps": []}, self.ctx)
        self.assertIn("尚未覆盖末尾", reason)
        text = report.complete_answer(self.ctx)
        self.assertIn("首个未读位置为第 41 行", text)
        self.assertIn("输出清单不能声称完整", text)

    def test_truncated_line_is_not_complete_until_local_inspection(self):
        self.script.write_text(" " * 450 + 'ggsave("late_column.png")\n', encoding="utf-8")
        result = self.call("read_file", {"path": "analysis.R", "count": 10})
        self.assertTrue(result["data"]["lines"][0]["truncated"])
        self.assertFalse(self.ctx["reading"]["analysis.R"]["complete"])
        inspected = self.call("inspect_script", {"script": "analysis.R"})
        self.assertEqual(inspected["data"]["outputs"][0]["path"], "late_column.png")
        self.assertTrue(self.ctx["reading"]["analysis.R"]["complete"])

    def test_edit_during_read_discards_result_and_progress(self):
        with patch("reading.file_version", side_effect=["version-before", "version-after"]):
            result = tools.call_tool(self.ctx, "Code", "read_file", {"path": "analysis.R", "count": 10})
        self.assertFalse(result["ok"])
        self.assertIn("读取期间发生变化", result["error"])
        self.assertEqual(result["evidence_ids"], [])
        self.assertEqual(self.ctx["reading"], {})

    def test_explicit_fragment_question_does_not_force_whole_file_analysis(self):
        calls = []
        def choose(agent, history, ctx):
            calls.append(agent.name)
            if len(calls) == 1:
                return "transfer_to_code", {"question": "只解释第 1–10 行", "scope": ".", "read_mode": "fragment"}
            if len(calls) == 2:
                return "read_file", {"path": "analysis.R", "start": 1, "count": 10}
            if len(calls) == 3:
                return "transfer_to_manager", {"summary": "仅解释指定片段", "gaps": [],
                    "evidence_ids": ctx["observations"][0]["result"]["evidence_ids"]}
            return ChatCompletionMessage(role="assistant", content="仅解释第 1–10 行。")
        with patch("scripts.parse_r", side_effect=AssertionError("片段任务不能强制整文件解析")):
            ctx = agent_loop.run(self.root, "只问第 1–10 行", choose)
        self.assertEqual(ctx["reading"]["analysis.R"]["ranges"], [[1, 10]])
        self.assertFalse(ctx["reading"]["analysis.R"]["inspection_complete"])
        self.assertEqual(ctx["code"][0]["status"], "submitted")
        self.assertEqual(len(calls), 4)

    def test_supported_r_outputs_and_dynamic_expression_are_preserved(self):
        text = ('write.table(x, "table.tsv")\nsave(x, file="workspace.RData")\n'
                'saveRDS(x, "state.rds")\npng("plot.png")\npdf(file="plot.pdf")\n'
                'ggsave(file.path(folder, "dynamic.png"))\n')
        self.script.write_text(text, encoding="utf-8")
        result = self.call("inspect_script", {"script": "analysis.R"})
        outputs = result["data"]["outputs"]
        self.assertEqual([row["path"] for row in outputs[:5]],
                         ["table.tsv", "workspace.RData", "state.rds", "plot.png", "plot.pdf"])
        self.assertIsNone(outputs[-1]["path"])
        self.assertIn("file.path", outputs[-1]["expression"])
        self.assertTrue(outputs[-1]["evidence_ids"])
        self.assertIn("未解析", report.code_summary(self.ctx))


if __name__ == "__main__":
    unittest.main()
