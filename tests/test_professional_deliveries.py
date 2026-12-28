"""持续成果与专业岗整理机会：只用临时 R 项目、假决策和真实 Swarm。"""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from openai import OpenAI
from openai.types.chat import ChatCompletionMessage

import agent_loop
import agent_state
import agents
import deliveries
import model_messages
import report
import tools
import model
from test_request_structure import completion, check_request


class ProfessionalDeliveryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        (self.root / "a.R").write_text('x <- read.csv("input.csv")\nwrite.csv(x, "result.csv")\n', encoding="utf-8")
        (self.root / ".Rhistory").write_text('source("a.R")\n', encoding="utf-8")
        self.ctx = agent_state.start(self.root, "输入输出及执行证据", "测试", 20)
        self.ctx["task"].append({"role": "Code", "question": "静态输入输出", "scope": "."})
        self.ctx["active_agent"] = "Code"
        network = patch("model.read_settings", side_effect=AssertionError("不能读取模型配置"))
        network.start()
        self.addCleanup(network.stop)

    def script(self):
        result = tools.call_tool(self.ctx, "Code", "inspect_script", {"script": "a.R"})
        self.assertTrue(result["ok"], result["error"])
        return result

    def test_static_relations_are_saved_during_tools_without_handoff_or_execution_claim(self):
        self.script()
        findings = deliveries.current(self.ctx, "Code")
        self.assertTrue(any("result.csv" in item["conclusion"] for item in findings))
        self.assertTrue(all(item["kind"] == "static_candidate" and item["origin"] == "tool" for item in findings))
        self.assertFalse(self.ctx["code"])
        self.assertIn("静态候选", report.partial_delivery(self.ctx, "Code", "测试限额")["summary"])
        before = len(findings)
        self.script()
        self.assertEqual(len(deliveries.current(self.ctx, "Code")), before)

    def test_non_slurm_execution_records_survive_local_partial_delivery(self):
        self.ctx["task"].append({"role": "Run", "question": "实际调用", "scope": "."})
        self.ctx["active_agent"] = "Run"
        result = tools.call_tool(self.ctx, "Run", "inspect_runs", {})
        self.assertTrue(result["ok"], result["error"])
        self.assertTrue(result["data"]["records"])
        findings = deliveries.current(self.ctx, "Run")
        self.assertTrue(findings)
        self.assertTrue(any("存在调用记录但未证实成功" in item["conclusion"] for item in findings))
        text = report.partial_delivery(self.ctx, "Run", "测试限额")["summary"]
        self.assertIn("a.R", text)
        self.assertNotIn("尚未形成完整结论", text)

    def test_metadata_only_delivery_requires_explicit_gap(self):
        result = tools.call_tool(self.ctx, "Code", "search_files", {"extension": ".r"})
        args = {"summary": "已经完成分析", "evidence_ids": result["evidence_ids"], "gaps": []}
        self.assertIn("行级", agent_loop.guard(agents.code_agent, "transfer_to_manager", args, self.ctx))
        args["gaps"] = ["仅确认候选文件存在，尚未分析内容"]
        self.assertFalse(agent_loop.guard(agents.code_agent, "transfer_to_manager", args, self.ctx))

    def test_findings_reject_wrong_role_fake_ids_and_model_verification_flags(self):
        result = self.script()
        item = {"kind": "static_candidate", "conclusion": "a.R 声明写出结果，未证明运行",
                "evidence_ids": result["evidence_ids"]}
        for changes in ({"kind": "execution_record"}, {"evidence_ids": ["E9999"]}, {"status": "已核实"}):
            args = {"findings": [{**item, **changes}]}
            before = copy.deepcopy(self.ctx["findings"])
            self.assertTrue(agent_loop.guard(agents.code_agent, "record_findings", args, self.ctx))
            self.assertFalse(json.loads(agents.record_findings(args["findings"], self.ctx))["ok"])
            self.assertEqual(self.ctx["findings"], before)

    def test_delivery_with_findings_reaches_manager_without_raw_code(self):
        calls = []
        def choose(agent, history, ctx):
            calls.append(agent.name)
            if len(calls) == 1:
                return "transfer_to_code", {"question": "输入输出", "scope": "."}
            if len(calls) == 2:
                return "inspect_script", {"script": "a.R"}
            if len(calls) == 3:
                ids = ctx["observations"][-1]["result"]["evidence_ids"]
                return "transfer_to_manager", {"summary": "已取得静态输入输出候选", "evidence_ids": ids,
                    "gaps": ["实际执行未核验"], "findings": [{"kind": "static_candidate",
                    "conclusion": "脚本声明输出 result.csv，实际运行未核验", "evidence_ids": ids}]}
            text = json.dumps(model_messages.prepare(history, ctx), ensure_ascii=False)
            self.assertIn("脚本声明输出 result.csv", text)
            self.assertNotIn('x <- read.csv', text)
            return ChatCompletionMessage(role="assistant", content="已取得静态候选，实际执行未核验。")
        ctx = agent_loop.run(self.root, "输入输出", choose)
        self.assertEqual(calls, ["Manager", "Code", "Code", "Manager"])
        self.assertTrue(ctx["code"][0]["findings"])
        self.assertEqual(ctx["code"][0]["status"], "partial")

    def test_four_investigation_decisions_allow_one_summary_request_with_only_delivery_tool(self):
        counts = {"Manager": 0, "Code": 0}
        def choose(agent, history, ctx):
            counts[agent.name] += 1
            if agent.name == "Manager":
                if counts["Manager"] == 1:
                    return "transfer_to_code", {"question": "静态关系", "scope": "."}
                return ChatCompletionMessage(role="assistant", content="静态关系已交付。")
            step = counts["Code"]
            if step == 1:
                return "inspect_script", {"script": "a.R"}
            ids = ctx["observations"][0]["result"]["evidence_ids"]
            if step <= 4:
                return "record_findings", {"findings": [{"kind": "static_candidate",
                    "conclusion": f"静态关系补充 {step}：输出为候选，不证明执行", "evidence_ids": ids}]}
            self.assertEqual(step, 5)
            self.assertTrue(ctx["summarizing"])
            self.assertEqual([fn.__name__ for fn in agent.functions], ["transfer_to_manager"])
            return "transfer_to_manager", {"summary": "已整理具体静态关系，实际执行未核验",
                                           "evidence_ids": ids, "gaps": []}
        ctx = agent_loop.run(self.root, "静态关系", choose)
        self.assertEqual(counts, {"Manager": 2, "Code": 5})
        self.assertEqual(ctx["decisions_left"], 13)
        self.assertTrue(ctx["code"][0]["findings"])
        self.assertTrue(agents.code_agent.functions)

    def test_stalled_searches_trigger_summary_and_cannot_execute_more_searches(self):
        counts = {"Manager": 0, "Code": 0}
        def choose(agent, history, ctx):
            counts[agent.name] += 1
            if agent.name == "Manager":
                if counts["Manager"] == 1:
                    return "transfer_to_code", {"question": "静态关系", "scope": "."}
                return ChatCompletionMessage(role="assistant", content="仅有清单，内容关系未核验。")
            step = counts["Code"]
            if step <= 2:
                return "search_files", {"name": str(step)}
            self.assertTrue(ctx["summarizing"])
            self.assertEqual(step, 3)
            return "read_file", {"path": "a.R"}
        with patch("project_files.read_page", side_effect=AssertionError("整理阶段不能继续读文件")):
            ctx = agent_loop.run(self.root, "静态关系", choose)
        self.assertEqual(counts, {"Manager": 2, "Code": 3})
        self.assertIn("未完成", ctx["stop"])
        self.assertFalse(any(obs["tool"] == "read_file" for obs in ctx["observations"]))

    def test_failed_summary_preserves_saved_static_findings(self):
        count = 0
        def choose(agent, history, ctx):
            nonlocal count
            if agent.name == "Manager":
                if not ctx["task"]:
                    return "transfer_to_code", {"question": "静态关系", "scope": "."}
                self.assertIn("result.csv", ctx["code"][0]["summary"])
                self.assertTrue(ctx["code"][0]["findings"])
                return ChatCompletionMessage(role="assistant", content="仅交付已取得候选关系。")
            count += 1
            if count == 1:
                return "inspect_script", {"script": "a.R"}
            if not ctx["summarizing"]:
                return "search_files", {"name": str(count)}
            raise RuntimeError("PRIVATE_SYNTHETIC_ERROR")
        ctx = agent_loop.run(self.root, "静态关系", choose)
        self.assertLessEqual(count, 5)
        self.assertTrue(ctx["code"][0]["findings"])
        self.assertNotIn("PRIVATE_SYNTHETIC_ERROR", ctx["answer"])
        self.assertIn("未完成", ctx["stop"])

    def test_summary_history_keeps_pairs_bounded_and_does_not_modify_original(self):
        messages = [{"role": "user", "content": "原任务"}]
        for number in range(4):
            messages.extend([{"role": "assistant", "tool_calls": [{"id": str(number)}]},
                             {"role": "tool", "tool_call_id": str(number), "content": "x" * 300}])
        before = copy.deepcopy(messages)
        selected = model_messages.summary_history(messages, limit=700)
        ids = {call["id"] for message in selected for call in message.get("tool_calls", [])}
        replies = {message["tool_call_id"] for message in selected if message["role"] == "tool"}
        self.assertEqual(ids, replies)
        self.assertLess(len(ids), 4)
        self.assertIn("省略", selected[-1]["content"])
        self.assertEqual(messages, before)

    def test_sdk_summary_has_only_delivery_tool_and_invalid_response_is_not_retried(self):
        bodies = []
        def transport(request):
            body = json.loads(request.content)
            check_request(self, body)
            bodies.append(body)
            number = len(bodies)
            if number == 1:
                return completion("transfer_to_code", {"question": "静态输入输出", "scope": "."})
            if number == 2:
                return completion("inspect_script", {"script": "a.R"})
            if number in (3, 4):
                return completion("search_files", {"name": "missing" + str(number)})
            if number == 5:
                self.assertEqual([tool["function"]["name"] for tool in body["tools"]], ["transfer_to_manager"])
                self.assertIn("result.csv", json.dumps(body, ensure_ascii=False))
                return httpx.Response(200, json={"id": "synthetic", "object": "chat.completion",
                    "created": 0, "model": "synthetic-model", "choices": []})
            self.assertEqual(number, 6)
            return completion(text="已取得静态输出候选，实际执行未核验。")
        with OpenAI(base_url="https://synthetic.invalid/v1", api_key="synthetic-key", max_retries=0,
                    http_client=httpx.Client(transport=httpx.MockTransport(transport), trust_env=False)) as client:
            session = model.Model(client, "synthetic-model")
            ctx = agent_loop.run(self.root, "静态输入输出", session.decide)
        self.assertEqual(session.stats["calls"], 6)
        self.assertTrue(ctx["code"][0]["findings"])
        self.assertIn("result.csv", ctx["code"][0]["summary"])
        self.assertIn("未完成", ctx["stop"])


if __name__ == "__main__":
    unittest.main()
