"""范围收束、预算预留和成果兜底；真实 Swarm，合成材料与假决策。"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openai.types.chat import ChatCompletionMessage

import agent_loop
import agent_state
import agents
import model_messages
import report
import tools


def answer(text):
    return ChatCompletionMessage(role="assistant", content=text)


class InvestigationClosingTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        (self.root / "00-log").mkdir()
        (self.root / "00-log/sacct.psv").write_text("JobID|State|ExitCode\n9|FAILED|1:0\n", encoding="utf-8")
        (self.root / "00-log/9.err").write_text("KeyError: 'score'\n", encoding="utf-8")
        (self.root / "00-log/9.out").write_text("JOB=9\n+ python a.py input.csv result.csv\n", encoding="utf-8")
        (self.root / "a.py").write_text("x = 1\n", encoding="utf-8")
        network = patch("model.configured", side_effect=AssertionError("不能调用真实模型"))
        network.start()
        self.addCleanup(network.stop)

    def delivery(self, ctx):
        ids = list(dict.fromkeys(item for obs in ctx["observations"][ctx["assignment_start"]:]
                                if obs["result"]["ok"] for item in obs["result"]["evidence_ids"]))[:40]
        return "transfer_to_manager", {"summary": "任务失败，残留文件不能证明成功",
                                       "evidence_ids": ids, "gaps": []}

    def test_failure_can_finish_without_code_or_trace(self):
        calls = []
        def choose(agent, history, ctx):
            calls.append(agent.name)
            if len(calls) == 1:
                return "transfer_to_run", {"question": "失败原因与产物", "scope": "."}
            if len(calls) == 2:
                return "inspect_job", {"job_id": "9"}
            if len(calls) == 3:
                return self.delivery(ctx)
            return answer("任务失败，残留文件不能证明成功。")
        ctx = agent_loop.run(self.root, "核验失败与产物", choose)
        self.assertEqual(calls, ["Manager", "Run", "Run", "Manager"])
        self.assertEqual(ctx["code"], [])
        self.assertEqual(ctx["trace"], [])
        self.assertIn("任务失败", ctx["answer"])

    def test_specialist_returns_before_reserved_manager_request(self):
        calls, events = [], []
        def choose(agent, history, ctx):
            calls.append(agent.name)
            if len(calls) == 1:
                return "transfer_to_run", {"question": "失败原因", "scope": "."}
            if len(calls) == 2:
                return "inspect_job", {"job_id": "9"}
            if len(calls) == 3:
                return "list_directory", {"path": "00-log"}
            self.assertEqual(agent.name, "Manager")
            self.assertEqual(agent.functions, [])
            self.assertTrue(ctx["closing"])
            self.assertIn("KeyError", ctx["runs"][0]["summary"])
            self.assertTrue(ctx["runs"][0]["evidence_ids"])
            prepared = json.dumps(model_messages.prepare(history, ctx), ensure_ascii=False)
            self.assertIn("仅汇总", prepared)
            return answer("已确认失败，仍有未核验部分。")
        ctx = agent_loop.run(self.root, "核验失败", choose, steps=4, on_event=events.append)
        self.assertEqual(calls, ["Manager", "Run", "Run", "Manager"])
        self.assertEqual(ctx["decisions_left"], 0)
        self.assertIn("未完成", ctx["stop"])
        self.assertEqual([(e["role"], e["target"]) for e in events if e["action"] == "handoff"],
                         [("Manager", "Run"), ("Run", "Manager")])
        # 只限制当前请求的副本，不能污染下一次调查的全局 Agent。
        self.assertTrue(agents.manager_agent.functions)

    def test_assignment_threshold_allows_a_summary_request_before_return(self):
        counts = {"Manager": 0, "Run": 0}
        actions = [("inspect_job", {"job_id": "9"}), ("read_file", {"path": "00-log/9.err"}),
                   ("list_directory", {"path": "00-log"}), ("search_files", {"name": "absent"})]
        def choose(agent, history, ctx):
            counts[agent.name] += 1
            if agent.name == "Manager":
                if counts["Manager"] == 1:
                    return "transfer_to_run", {"question": "核验失败", "scope": "."}
                self.assertTrue(ctx["runs"][0]["findings"])
                return answer("仅总结已核验失败，其他部分未完成。")
            self.assertLessEqual(counts["Run"], 4)
            if ctx["summarizing"]:
                self.assertEqual([function.__name__ for function in agent.functions], ["transfer_to_manager"])
                return self.delivery(ctx)
            return actions[counts["Run"] - 1]
        ctx = agent_loop.run(self.root, "核验失败", choose)
        self.assertEqual(counts, {"Manager": 2, "Run": 4})
        self.assertEqual(len(ctx["runs"]), 1)
        self.assertIn("KeyError", json.dumps(ctx["runs"][0]["findings"]))
        self.assertEqual(ctx["active_agent"], "Manager")
        self.assertEqual(ctx["handoffs_left"], 6)
        self.assertIn("调查完成", ctx["stop"])

    def test_closing_cannot_dispatch_even_if_provider_ignores_tool_restriction(self):
        number = 0
        def choose(agent, history, ctx):
            nonlocal number
            number += 1
            if number == 1:
                return "transfer_to_run", {"question": "核验失败", "scope": "."}
            if number == 2:
                return "inspect_job", {"job_id": "9"}
            if number == 3:
                return self.delivery(ctx)
            self.assertEqual(agent.functions, [])
            return "transfer_to_code", {"question": "可选补查", "scope": "."}
        ctx = agent_loop.run(self.root, "核验失败", choose, steps=4)
        self.assertEqual(number, 4)
        self.assertEqual(len(ctx["task"]), 1)
        self.assertFalse(ctx["code"])
        self.assertIn("未完成", ctx["stop"])
        self.assertIn("KeyError", ctx["answer"])
        self.assertIn("不能证明成功", ctx["answer"])
        self.assertNotIn("已浏览", ctx["answer"])

    def test_fallback_preserves_delivered_conclusions_and_validates_citations(self):
        ctx = agent_state.start(self.root, "核验失败", "测试", 20)
        result = tools.call_tool(ctx, "Run", "inspect_job", {"job_id": "9"})
        self.assertTrue(result["ok"], result["error"])
        ctx["runs"].append({"summary": "失败结论 [E9999]", "evidence_ids": result["evidence_ids"],
                            "gaps": [], "records": [result]})
        ctx["gaps"] = ["内容完整性尚未核验", "内容完整性尚未核验"]
        text = report.complete_answer(ctx)
        self.assertIn("KeyError: 'score'", text)
        self.assertIn("失败", text)
        self.assertNotIn("[E9999]", text)
        self.assertEqual(text.count("内容完整性尚未核验"), 1)
        self.assertNotIn("已浏览", text)
        self.assertTrue(report.complete_answer(ctx, "保留非空回答").startswith("保留非空回答"))

    def test_empty_budget_does_not_request_a_model_or_claim_findings(self):
        calls = []
        def choose(agent, history, ctx):
            calls.append(agent.name)
            return "transfer_to_run", {"question": "核验失败", "scope": "."}
        ctx = agent_loop.run(self.root, "核验失败", choose, steps=1)
        self.assertEqual(calls, ["Manager"])
        self.assertEqual(ctx["active_agent"], "Manager")
        self.assertIn("未完成", ctx["stop"])
        self.assertIn("尚未形成完整结论", ctx["answer"])


if __name__ == "__main__":
    unittest.main()
