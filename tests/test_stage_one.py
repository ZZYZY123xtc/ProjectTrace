"""仅合成临时项目和假决策源；真实调用官方 Swarm 和本地工具。"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from openai.types.chat import ChatCompletionMessage
import agent_loop
import agent_state
import agents
import lineage
import model_messages
import offline
import report
import tools


class StageOneTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        for name, content in {
            "a.r": "x <- 1", "b.r": "y <- 2", "a.py": "x = 1\n",
            "00-log/sacct.psv": "JobID|State|ExitCode\n9|FAILED|1:0\n",
            "00-log/9.err": "KeyError: 'score'\n",
            "00-log/9.out": "JOB=9\n+ python a.py input.csv result.csv\n",
            "report.md": "[结果](result.csv)\n", "result.csv": "score\n1\n",
            ".private/hidden.py": "PRIVATE_MARKER", "terminal.txt": "RUN_MARKER",
            "config.json": "CODE_MARKER", ".env": "SECRET_MARKER",
        }.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

    def run_plan(self, steps, budget=20):
        pending = iter(steps)
        def decide(agent, history, ctx):
            expected, decision = next(pending)
            self.assertEqual(agent.name, expected)
            return decision
        return agent_loop.run(self.root, "合成调查", decide, steps=budget)

    def test_nonempty_answer_and_citations_survive_inventory(self):
        ctx = agent_state.start(self.root, "顺序", "测试", 20)
        tools.call_tool(ctx, "Manager", "search_files", {"extension": ".r"})
        text = "仅凭文件清单无法确定实际顺序。"
        self.assertTrue(report.complete_answer(ctx, text).startswith(text))
        self.assertIn("仅有文件清单", report.complete_answer(ctx))
        self.assertNotIn("[E9999]", report.complete_answer(ctx, "未知 [E9999]"))
        obs = ctx["observations"][0]
        self.assertIn("2 个", report.file_summary(obs))

    def test_manager_only_listing(self):
        ctx = self.run_plan([
            ("Manager", ("search_files", {"extension": ".r"})),
            ("Manager", ChatCompletionMessage(role="assistant", content="R 文件共 2 个。")),
        ])
        self.assertTrue(ctx["answer"].startswith("R 文件共 2 个"))
        self.assertEqual(ctx["handoffs_left"], 8)
        self.assertFalse(ctx["task"])

    def test_run_handoff_and_ledger(self):
        ctx = self.run_plan([
            ("Manager", ("transfer_to_run", {"question": "任务 9 为何失败", "scope": "."})),
            ("Run", ("inspect_job", {"job_id": "9"})),
            ("Run", ("transfer_to_manager", {"summary": "任务失败", "evidence_ids": ["E0001"], "gaps": []})),
            ("Manager", ChatCompletionMessage(role="assistant", content="任务失败 [E0001]")),
        ])
        self.assertEqual(ctx["active_agent"], "Manager")
        self.assertEqual(ctx["runs"][0]["records"][0]["data"]["run_status"], "失败")
        self.assertEqual(ctx["handoffs_left"], 6)

    def test_six_real_handoffs_and_trace_never_rescans_jobs(self):
        decisions = [
            ("Manager", ("transfer_to_code", {"question": "静态流程", "scope": "."})),
            ("Code", ("inspect_script", {"script": "a.py"})),
            ("Code", ("transfer_to_manager", {"summary": "赋值", "evidence_ids": ["E0001"], "gaps": []})),
            ("Manager", ("transfer_to_run", {"question": "执行台账", "scope": "."})),
            ("Run", ("inspect_job", {"job_id": "9"})),
            ("Run", ("transfer_to_manager", {"summary": "失败", "evidence_ids": ["E0002"], "gaps": []})),
            ("Manager", ("transfer_to_trace", {"question": "报告来源", "scope": "."})),
            ("Trace", ("trace_report", {"report": "report.md"})),
            ("Trace", ("transfer_to_manager", {"summary": "来源未核验", "evidence_ids": [], "gaps": ["失败产物不能证明成功"]})),
            ("Manager", ChatCompletionMessage(role="assistant", content="来源仍未核验。")),
        ]
        original = tools.actions.jobs.list_jobs
        calls = []
        def checked(root):
            calls.append(root)
            if len(calls) > 1:
                raise AssertionError("Trace 重新扫日志")
            return original(root)
        with patch("jobs.list_jobs", side_effect=checked):
            ctx = self.run_plan(decisions)
        self.assertEqual(len(calls), 1)
        self.assertEqual(ctx["handoffs_left"], 2)
        self.assertEqual(len([h for h in ctx["history"] if h.get("action") == "handoff"]), 6)
        self.assertTrue(ctx["code"] and ctx["runs"] and ctx["trace"])

    def test_denials_never_execute_business_function(self):
        for role, name, args in [
            ("Code", "read_file", {"path": "00-log/9.err"}),
            ("Run", "read_file", {"path": "a.py"}),
            ("Manager", "inspect_job", {"job_id": "9"}),
            ("Trace", "read_file", {"path": "a.py"}),
            ("Code", "read_file", {"path": ".private/hidden.py"}),
            ("Code", "read_file", {"path": "../a.py"}),
            ("Code", "read_file", {"path": "a.py."}),
            ("Run", "read_file", {"path": ".env"}),
        ]:
            with self.subTest(role=role, args=args):
                ctx = agent_state.start(self.root, "权限", "测试", 20)
                fn, desc, key = tools.TOOLS[name]
                with patch.dict(tools.TOOLS, {name: (unittest.mock.Mock(side_effect=AssertionError("被执行")), desc, key)}):
                    result = tools.call_tool(ctx, role, name, args)
                self.assertFalse(result["ok"])
                self.assertFalse(ctx["evidence"])
                self.assertEqual(ctx["history"][-1]["status"], "失败")

    def test_content_search_is_filtered_before_read(self):
        for role, query in [("Code", "RUN_MARKER"), ("Run", "CODE_MARKER"), ("Trace", "PRIVATE_MARKER")]:
            ctx = agent_state.start(self.root, "搜索", "测试", 20)
            result = tools.call_tool(ctx, role, "search_text", {"query": query})
            self.assertTrue(result["ok"])
            self.assertEqual(result["data"]["matches"], [])

    def test_mixed_handoff_batch_is_atomic_and_correctable(self):
        mixed = offline.message("search_files", {}, 1)
        mixed.tool_calls.extend(offline.message("transfer_to_run", {"question": "核验", "scope": "."}, 2).tool_calls)
        ctx = self.run_plan([
            ("Manager", mixed),
            ("Manager", ChatCompletionMessage(role="assistant", content="尚未取得证据")),
        ])
        self.assertFalse(ctx["observations"])
        self.assertFalse(ctx["task"])
        self.assertEqual(ctx["handoffs_left"], 8)
        self.assertEqual(len([m for m in ctx["messages"] if m["role"] == "tool"]), 2)

    def test_delivery_validation_and_no_cross_role_overwrite(self):
        ctx = agent_state.start(self.root, "校验", "测试", 20)
        for args in [
            {"summary": "伪造", "evidence_ids": ["E9999"], "gaps": []},
            {"summary": "空交付", "evidence_ids": [], "gaps": []},
            {"summary": "越权", "evidence_ids": [], "gaps": ["缺证"], "runs": []},
        ]:
            self.assertTrue(agent_loop.guard(agents.code_agent, "transfer_to_manager", args, ctx))
        self.assertEqual(ctx["handoffs_left"], 8)

    def test_missing_trace_materials_are_explicit(self):
        ctx = agent_state.start(self.root, "溯源", "测试", 20)
        with patch("jobs.list_jobs", side_effect=AssertionError("不应扫日志")):
            result = tools.call_tool(ctx, "Trace", "trace_report", {"report": "report.md"})
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["data"]["issues"]), 2)
        self.assertEqual(result["data"]["references"][0]["verification"], "来源未核验")

    def test_budget_returns_specialist_to_manager(self):
        ctx = self.run_plan([
            ("Manager", ("transfer_to_run", {"question": "执行记录", "scope": "."})),
        ], budget=1)
        self.assertEqual(ctx["active_agent"], "Manager")
        self.assertIn("预算", ctx["stop"])
        self.assertTrue(ctx["gaps"])

    def test_specialist_plain_text_cannot_finish(self):
        ctx = self.run_plan([
            ("Manager", ("transfer_to_code", {"question": "静态流程", "scope": "."})),
            ("Code", ChatCompletionMessage(role="assistant", content="假装已完成")),
        ], budget=2)
        self.assertEqual(ctx["active_agent"], "Manager")
        self.assertNotIn("假装已完成", ctx["answer"])

    def test_model_messages_hide_raw_other_role_data(self):
        ctx = agent_state.start(self.root, "问题", "测试", 20)
        history = [
            {"role": "assistant", "sender": "Code", "tool_calls": [
                {"id": "x", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "x", "content": json.dumps({"lines": ["RAW_CODE"]})},
        ]
        for role in ("Manager", "Trace"):
            ctx["active_agent"] = role
            prepared = model_messages.prepare(history, ctx)
            self.assertNotIn("RAW_CODE", json.dumps(prepared))
            self.assertFalse(any(message.get("tool_calls") or message["role"] == "tool"
                                 for message in prepared))

    def test_normal_multi_tool_batch(self):
        batch = offline.message("search_files", {"extension": ".r"}, 1)
        batch.tool_calls.extend(offline.message("list_directory", {}, 2).tool_calls)
        ctx = self.run_plan([
            ("Manager", batch),
            ("Manager", ChatCompletionMessage(role="assistant", content="已取得两份元数据")),
        ])
        self.assertEqual(len(ctx["observations"]), 2)
        self.assertTrue(all(obs["result"]["ok"] for obs in ctx["observations"]))

    def test_loop_guard_does_not_dispatch_unauthorized_tool(self):
        fn, desc, key = tools.TOOLS["inspect_job"]
        with patch.dict(tools.TOOLS, {"inspect_job": (unittest.mock.Mock(side_effect=AssertionError("被执行")), desc, key)}):
            ctx = self.run_plan([
                ("Manager", ("inspect_job", {"job_id": "9"})),
                ("Manager", ChatCompletionMessage(role="assistant", content="尚无日志证据")),
            ])
        self.assertFalse(ctx["observations"])
        self.assertFalse(ctx["evidence"])
        self.assertEqual(ctx["history"][0]["status"], "失败")

    def test_scope_is_enforced_before_search(self):
        ctx = agent_state.start(self.root, "范围", "测试", 20)
        ctx["task"].append({"role": "Code", "question": "范围", "scope": "00-log"})
        result = tools.call_tool(ctx, "Code", "search_text", {"query": "x"})
        self.assertFalse(result["ok"])

    def test_slurm_cannot_read_source_as_log(self):
        (self.root / "00-log/sacct.psv").write_text(
            "JobID|State|ExitCode|StdErr\n9|FAILED|1:0|a.py\n", encoding="utf-8")
        import job_logs
        original = job_logs.read_text
        def checked(path):
            self.assertNotEqual(path.suffix, ".py")
            return original(path)
        with patch("job_logs.read_text", side_effect=checked):
            result = tools.call_tool(agent_state.start(self.root, "范围", "测试", 20), "Run", "inspect_job", {"job_id": "9"})
        self.assertTrue(result["ok"])
        self.assertTrue(any("日志路径类型" in issue for issue in result["data"]["issues"]))

    def test_static_dependencies_are_candidates(self):
        graph = lineage.graph_from_records([], [], [
            {"source_script": "a.py", "path": "result.csv", "role": "输出", "line": 1}])
        self.assertEqual(graph["edges"][0]["relation"], "静态依赖候选")
        self.assertIn("未核验执行", graph["edges"][0]["verification"])

    def test_handoff_schema_is_array(self):
        from swarm.util import function_to_json
        schema = function_to_json(agents.transfer_to_manager)["function"]["parameters"]
        self.assertEqual(schema["properties"]["evidence_ids"]["type"], "array")

    def test_context_isolation(self):
        first = agent_state.start(self.root, "一", "测试", 20)
        second = agent_state.start(self.root, "二", "测试", 20)
        first["code"].append({"summary": "局部成果"})
        first["gaps"].append("局部缺证")
        self.assertFalse(second["code"])
        self.assertFalse(second["gaps"])


if __name__ == "__main__":
    unittest.main()
