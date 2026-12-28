"""问题清单：真实工具核验、反例、提前收尾和最后请求失败；不联网。"""
import copy
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from openai import OpenAI
from openai.types.chat import ChatCompletionMessage

import agent_loop
import agent_state
import agents
import model
import report
import tools
from test_request_structure import completion, check_request


def questions(target="73101"):
    return [{"question": "运行直接错误", "kind": "job_error", "target": target},
            {"question": "残留文件能否证明成功", "kind": "output_success", "target": target}]


class QuestionChecksTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parents[1] / "examples/slurm"
        self.ctx = agent_state.start(self.root, "核验直接报错及残留文件", "测试", 20)
        network = patch("model.read_settings", side_effect=AssertionError("不能读取真实配置"))
        network.start()
        self.addCleanup(network.stop)

    def plan(self, checks=None):
        result = json.loads(agents.plan_checks(checks or questions(), self.ctx))
        self.assertTrue(result["ok"], result)

    def inspect(self, target="73101"):
        result = tools.call_tool(self.ctx, "Run", "inspect_job", {"job_id": target})
        self.assertTrue(result["ok"], result["error"])
        agent_state.refresh_checks(self.ctx)
        return result

    def test_model_cannot_supply_status_answer_evidence_or_replace_checklist(self):
        for extra in ("status", "answer", "evidence_ids"):
            checks = questions()
            checks[0][extra] = "伪造"
            self.assertTrue(agent_loop.guard(agents.manager_agent, "plan_checks", {"checks": checks}, self.ctx))
            self.assertFalse(json.loads(agents.plan_checks(checks, self.ctx))["ok"])
        self.plan()
        before = copy.deepcopy(self.ctx["checks"])
        self.assertFalse(json.loads(agents.plan_checks(questions("73104"), self.ctx))["ok"])
        self.assertEqual(self.ctx["checks"], before)

    def test_specialist_cannot_register_checks(self):
        self.ctx["active_agent"] = "Run"
        self.assertTrue(agent_loop.guard(agents.run_agent, "plan_checks", {"checks": questions()}, self.ctx))
        self.assertFalse(json.loads(agents.plan_checks(questions(), self.ctx))["ok"])
        self.assertEqual(self.ctx["checks"], [])

    def test_matching_task_fact_type_and_sources_verify_checks(self):
        self.plan()
        self.inspect()
        self.assertTrue(all(item["status"] == "已核实" for item in self.ctx["checks"]))
        self.assertIn("KeyError: 'score'", self.ctx["checks"][0]["answer"])
        self.assertIn("不能", self.ctx["checks"][1]["answer"])
        for item in self.ctx["checks"]:
            self.assertTrue(item["evidence_ids"])
            self.assertTrue(set(item["evidence_ids"]).issubset(self.ctx["evidence"]))
        self.assertEqual(agent_state.next_action(self.ctx), "answer")

    def test_wrong_task_and_directory_evidence_do_not_verify(self):
        self.plan()
        tools.call_tool(self.ctx, "Manager", "list_directory", {})
        self.inspect("73104")
        self.assertTrue(self.ctx["evidence"])
        self.assertTrue(all(item["status"] == "未核验" for item in self.ctx["checks"]))
        self.assertEqual(agent_state.next_action(self.ctx), "investigate")

    def test_existing_ids_with_wrong_source_cannot_prove_fact(self):
        self.plan()
        self.inspect()
        for key in self.ctx["evidence"]:
            self.ctx["evidence"][key] = {"file": "03_report/weekly.md", "line": 3}
        agent_state.refresh_checks(self.ctx)
        self.assertTrue(all(item["status"] == "未核验" for item in self.ctx["checks"]))

    def test_same_task_status_evidence_cannot_prove_an_error(self):
        self.plan([{"question": "运行直接错误", "kind": "job_error", "target": "73104"}])
        self.inspect("73104")
        self.assertTrue(self.ctx["evidence"])
        self.assertEqual(self.ctx["checks"][0]["status"], "未核验")

    def test_unknown_question_type_stays_unverified(self):
        self.plan(questions() + [{"question": "更上游的科研根因", "kind": "other", "target": ""}])
        self.inspect()
        self.assertEqual(self.ctx["checks"][-1]["status"], "未核验")
        self.assertEqual(agent_state.next_action(self.ctx), "investigate")
        text = report.complete_answer(self.ctx)
        self.assertIn("KeyError", text)
        self.assertIn("更上游的科研根因：未核验", text)

    def test_new_conflicting_result_does_not_reuse_old_verification(self):
        self.plan()
        self.inspect()
        newer = copy.deepcopy(self.ctx["observations"][-1])
        newer["result"]["data"].update(run_status="冲突", facts=[])
        self.ctx["observations"].append(newer)
        agent_state.refresh_checks(self.ctx)
        self.assertTrue(all(item["status"] == "未核验" for item in self.ctx["checks"]))

    def provider(self, final, calls):
        def choose(agent, history, ctx):
            calls.append(agent.name)
            if len(calls) == 1:
                return "plan_checks", {"checks": questions()}
            if len(calls) == 2:
                return "transfer_to_run", {"question": "核验直接报错及残留文件", "scope": "."}
            if len(calls) == 3:
                return "inspect_job", {"job_id": "73101"}
            self.assertEqual(agent.name, "Manager")
            self.assertEqual(agent.functions, [])
            return final(ctx)
        return choose

    def test_verified_questions_close_early_with_real_handoff_without_extra_model_turn(self):
        calls, events = [], []
        ctx = agent_loop.run(self.root, "核验直接报错及残留文件", self.provider(
            lambda ctx: ChatCompletionMessage(role="assistant", content="任务失败，残留文件不能证明成功。"), calls),
            on_event=events.append)
        self.assertEqual(calls, ["Manager", "Manager", "Run", "Manager"])
        self.assertEqual(ctx["decisions_left"], 16)
        self.assertEqual(ctx["active_agent"], "Manager")
        self.assertEqual([(e["role"], e["target"]) for e in events if e["action"] == "handoff"],
                         [("Manager", "Run"), ("Run", "Manager")])
        self.assertFalse(ctx["code"] or ctx["trace"])
        self.assertIn("调查完成", ctx["stop"])
        self.assertIn("KeyError", ctx["answer"])

    def test_summary_exception_returns_local_verified_answer_without_retry(self):
        calls = []
        def fail(ctx):
            raise model.ModelRequestError({"error_type": "APITimeoutError", "timeout_phase": "read"})
        ctx = agent_loop.run(self.root, "核验失败", self.provider(fail, calls))
        self.assertEqual(len(calls), 4)
        self.assertIn("本地交付", ctx["stop"])
        self.assertIn("未完成", ctx["stop"])
        self.assertIn("KeyError", ctx["answer"])
        self.assertEqual(ctx["failure"]["timeout_phase"], "read")

    def test_summary_tool_call_cannot_reopen_investigation(self):
        calls = []
        ctx = agent_loop.run(self.root, "核验失败", self.provider(
            lambda ctx: ("transfer_to_code", {"question": "额外调查", "scope": "."}), calls))
        self.assertEqual(len(calls), 4)
        self.assertEqual(len(ctx["task"]), 1)
        self.assertFalse(ctx["code"])
        self.assertIn("本地交付", ctx["stop"])

    def test_invalid_summary_citation_uses_local_checks_instead_of_inventory(self):
        calls = []
        ctx = agent_loop.run(self.root, "核验失败", self.provider(
            lambda ctx: ChatCompletionMessage(role="assistant", content="错误引用 [E9999]"), calls))
        self.assertEqual(len(calls), 4)
        self.assertIn("本地交付", ctx["stop"])
        self.assertIn("KeyError", ctx["answer"])
        self.assertNotIn("[E9999]", ctx["answer"])
        self.assertNotIn("已浏览", ctx["answer"])

    def test_sdk_invalid_final_response_is_not_retried(self):
        bodies = []
        def transport(request):
            body = json.loads(request.content)
            check_request(self, body)
            bodies.append(body)
            if len(bodies) == 1:
                return completion("plan_checks", {"checks": questions()})
            if len(bodies) == 2:
                return completion("transfer_to_run", {"question": "核验失败", "scope": "."})
            if len(bodies) == 3:
                return completion("inspect_job", {"job_id": "73101"})
            self.assertEqual(len(bodies), 4)
            self.assertFalse(body.get("tools"))
            return httpx.Response(200, json={"id": "synthetic", "object": "chat.completion",
                                           "created": 0, "model": "synthetic-model", "choices": []})
        with OpenAI(base_url="https://synthetic.invalid/v1", api_key="synthetic-key", max_retries=0,
                    http_client=httpx.Client(transport=httpx.MockTransport(transport), trust_env=False)) as client:
            session = model.Model(client, "synthetic-model")
            ctx = agent_loop.run(self.root, "核验失败", session.decide)
        self.assertEqual(session.stats["calls"], 4)
        self.assertIn("KeyError", ctx["answer"])
        self.assertIn("本地交付", ctx["stop"])


if __name__ == "__main__":
    unittest.main()
