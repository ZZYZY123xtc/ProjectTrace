"""静态分析完成、交付失败后恢复和拒绝诊断；不读取科研资料或调用模型。"""
import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from openai.types.chat import ChatCompletionMessage

import agent_loop
import agent_state
import agents
import report
import tools
import model_messages


class CompletionStatusTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        (self.root / "analysis.R").write_text('x <- 1\n' * 99 + 'ggsave("figure.png")\n', encoding="utf-8")
        for target, kwargs in [("r_backend.executable", {"return_value": None}),
                               ("model.read_settings", {"side_effect": AssertionError("no real model")})]:
            mock = patch(target, **kwargs)
            mock.start()
            self.addCleanup(mock.stop)
        self.ctx = agent_state.start(self.root, "解释脚本", "测试", 20)
        agents.plan_checks([{"kind": "static_analysis", "question": "脚本用途", "target": "analysis.R"}], self.ctx)

    def assign(self):
        self.ctx["active_agent"] = "Code"
        self.ctx["assignment_start"] = len(self.ctx["observations"])
        self.ctx["task"].append({"role": "Code", "question": "解释代码", "scope": ".", "read_mode": "whole"})

    def inspect(self):
        result = tools.call_tool(self.ctx, "Code", "inspect_script", {"script": "analysis.R"})
        self.assertTrue(result["ok"])
        return result["evidence_ids"]

    def test_full_coverage_requires_model_analysis_delivery_not_just_tool_facts(self):
        self.assign()
        ids = self.inspect()
        agent_state.refresh_checks(self.ctx)
        self.assertFalse(agent_state.checks_complete(self.ctx))
        agents.transfer_to_manager("脚本声明生成图；实际生成未核验", ids, [], self.ctx)
        agent_state.refresh_checks(self.ctx)
        self.assertEqual(self.ctx["checks"][0]["status"], "已分析")
        self.assertIn("模型解释未独立核实", report.check_summary(self.ctx))
        self.assertEqual(agent_state.next_action(self.ctx), "answer")

    def test_partial_file_or_changed_version_cannot_complete(self):
        self.assign()
        result = tools.call_tool(self.ctx, "Code", "read_file", {"path": "analysis.R", "count": 40})
        agents.transfer_to_manager("只有前40行", result["evidence_ids"], ["尚未读完"], self.ctx)
        agent_state.refresh_checks(self.ctx)
        self.assertFalse(agent_state.checks_complete(self.ctx))
        ids = self.inspect()
        agents.transfer_to_manager("完整分析", ids, [], self.ctx)
        agent_state.refresh_checks(self.ctx)
        self.assertTrue(agent_state.checks_complete(self.ctx))
        (self.root / "analysis.R").write_text('ggsave("changed.png")\n', encoding="utf-8")
        self.inspect()
        agent_state.refresh_checks(self.ctx)
        self.assertFalse(agent_state.checks_complete(self.ctx))

    def test_other_or_runtime_question_never_becomes_verified_from_static_analysis(self):
        self.ctx["checks"].extend([{"kind": "other", "question": "最终采用版本", "target": ""},
                                   {"kind": "job_status", "question": "运行成功吗", "target": "9"}])
        self.assign()
        agents.transfer_to_manager("完整静态解释", self.inspect(), [], self.ctx)
        agent_state.refresh_checks(self.ctx)
        self.assertEqual([row["status"] for row in self.ctx["checks"]], ["已分析", "未核验", "未核验"])
        self.assertFalse(agent_state.checks_complete(self.ctx))

    def test_latest_partial_delivery_does_not_reuse_earlier_completion(self):
        self.assign()
        ids = self.inspect()
        agents.transfer_to_manager("完整解释", ids, [], self.ctx)
        self.assign()
        agents.transfer_to_manager("还需核对", ids, ["尚缺分析"], self.ctx)
        agent_state.refresh_checks(self.ctx)
        self.assertFalse(agent_state.checks_complete(self.ctx))

    def test_recovery_does_not_clear_other_role_or_unrelated_gaps(self):
        self.ctx["code"] = [{"automatic": True, "coverage": [{"path": "different.R"}],
                            "gaps": ["未解决"], "task": {"question": "另一个问题"}, "status": "partial"}]
        self.ctx["gaps"] = ["未解决", "独立缺口"]
        self.ctx["budget_limited"] = True
        agent_state.refresh_recovery(self.ctx)
        self.assertEqual(self.ctx["gaps"], ["未解决", "独立缺口"])
        self.assertTrue(self.ctx["budget_limited"])

    def test_same_task_text_cannot_resolve_a_different_unread_file(self):
        self.assign()
        agents.transfer_to_manager("静态解释", self.inspect(), [], self.ctx)
        old = {"automatic": True, "coverage": [{"path": "unread.R"}], "gaps": ["旧文件未读"],
               "task": self.ctx["code"][0]["task"], "status": "partial"}
        self.ctx["code"].insert(0, old)
        self.ctx["gaps"] = ["旧文件未读"]
        self.ctx["budget_limited"] = True
        agent_state.refresh_checks(self.ctx)
        agent_state.refresh_recovery(self.ctx)
        self.assertFalse(old.get("resolved", False))
        self.assertTrue(self.ctx["budget_limited"])
        self.assertIn("旧文件未读", self.ctx["gaps"])

    def test_rejected_summary_then_successful_supplement_finishes_static_analysis(self):
        events, counts = [], {}
        def choose(agent, history, ctx):
            if agent.name == "Manager":
                if not ctx["checks"]:
                    return "plan_checks", {"checks": [{"question": "解释脚本", "kind": "static_analysis", "target": "analysis.R"}]}
                if len(ctx["code"]) < 2:
                    return "transfer_to_code", {"question": "完整分析" if not ctx["code"] else "补充分析", "scope": "."}
                self.assertEqual(agent.functions, [])
                self.assertIn("已由补查覆盖", str(model_messages.prepare(history, ctx)))
                return ChatCompletionMessage(role="assistant", content="脚本声明输出 figure.png，实际生成未核验。")
            assignment = len(ctx["task"])
            counts[assignment] = counts.get(assignment, 0) + 1
            number = counts[assignment]
            ids = ctx.get("reading", {}).get("analysis.R", {}).get("evidence_ids", [])
            delivery = {"summary": "完整静态解释，输出 figure.png，实际生成未核验", "evidence_ids": [ids[-1]] if ids else [], "gaps": []}
            if assignment == 1:
                if number == 1:
                    return "inspect_script", {"script": "analysis.R"}
                if number in (2, 3):
                    return "read_file", {"path": "analysis.R", "start": 1 if number == 2 else 81, "count": 80 if number == 2 else 20, "resume": False}
                delivery["evidence_ids"] = [ids[-1]] * 41
                return "transfer_to_manager", delivery
            if number == 1:
                return "record_findings", {"findings": [{"kind": "static_candidate", "conclusion": "脚本声明写出 figure.png，不证明实际生成", "evidence_ids": [ids[-1]]}]}
            if number in (2, 3):
                delivery["summary"] = "x" * 2001
            return "transfer_to_manager", delivery
        ctx = agent_loop.run(self.root, "解释这个脚本", choose, on_event=events.append)
        self.assertIn("静态代码分析已完成", ctx["stop"])
        self.assertGreater(ctx["decisions_left"], 0)
        self.assertEqual(ctx["checks"][0]["status"], "已分析")
        self.assertTrue(ctx["code"][0]["resolved"])
        self.assertFalse(ctx["budget_limited"])
        self.assertEqual(ctx["gaps"], [])
        self.assertFalse(ctx["runs"] or ctx["trace"])
        summaries = [event["summary"] for event in events]
        self.assertTrue(any("当前 41" in row for row in summaries))
        self.assertTrue(any("当前 2001" in row for row in summaries))

    def test_diagnostics_identify_field_type_index_and_length_without_echoing_content(self):
        self.assign()
        base = {"summary": "分析", "evidence_ids": [], "gaps": ["缺证"]}
        cases = [("summary", [], "summary 必须"), ("summary", "x" * 2001, "当前 2001"),
                 ("gaps", "private", "gaps 必须"), ("evidence_ids", [1], "evidence_ids[0]"),
                 ("gaps", ["x" * 1001], "当前 1001"), ("evidence_ids", ["E0001"] * 41, "当前 41")]
        for key, value, expected in cases:
            args = copy.deepcopy(base)
            args[key] = value
            reason = agent_loop.guard(agents.code_agent, "transfer_to_manager", args, self.ctx)
            self.assertIn(expected, reason)
            self.assertNotIn("private", reason)


if __name__ == "__main__":
    unittest.main()
