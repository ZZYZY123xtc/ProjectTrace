"""真实 SDK 序列化到 MockTransport；不读取配置，不联网，不执行样例脚本。"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from openai import OpenAI

import agents
import agent_loop
import agent_state
import model
import model_messages


def completion(name=None, args=None, text=None):
    message = {"role": "assistant", "content": text}
    if name:
        message["tool_calls"] = [{"id": "call_" + name, "type": "function",
                                  "function": {"name": name, "arguments": json.dumps(args)}}]
    return httpx.Response(200, json={"id": "synthetic", "object": "chat.completion", "created": 0,
                                   "model": "synthetic-model", "choices": [{"index": 0,
                                   "finish_reason": "tool_calls" if name else "stop", "message": message}]})


def check_request(case, body):
    """检查消息配对与工具定义，不输出消息正文、工具参数或请求头。"""
    pending = set()
    for message in body["messages"]:
        case.assertNotIn("sender", message)
        if message["role"] == "tool":
            case.assertIn(message["tool_call_id"], pending)
            pending.remove(message["tool_call_id"])
        else:
            case.assertFalse(pending, "工具响应必须紧跟调用且完整配对")
            for call in message.get("tool_calls", []):
                case.assertNotIn(call["id"], pending)
                pending.add(call["id"])
                case.assertIsInstance(json.loads(call["function"]["arguments"]), dict)
    case.assertFalse(pending)
    for tool in body.get("tools") or []:
        params = tool["function"]["parameters"]
        case.assertNotIn("context_variables", params["properties"])
        case.assertTrue(set(params["required"]).issubset(params["properties"]))
        for field in params["properties"].values():
            if field["type"] == "array":
                if tool["function"]["name"] == "plan_checks":
                    case.assertEqual(field["items"]["type"], "object")
                    case.assertFalse(field["items"]["additionalProperties"])
                else:
                    case.assertEqual(field["items"], {"type": "string"})
    case.assertFalse(body["stream"])
    case.assertFalse(body.get("parallel_tool_calls", False))


class RequestStructureTests(unittest.TestCase):
    def client(self, transport):
        client = OpenAI(base_url="https://synthetic.invalid/v1", api_key="synthetic-test-key",
                        max_retries=0, http_client=httpx.Client(
                            transport=httpx.MockTransport(transport), trust_env=False))
        self.addCleanup(client.close)
        return client

    def test_all_four_roles_send_complete_tool_schemas(self):
        bodies = []
        def transport(request):
            body = json.loads(request.content)
            check_request(self, body)
            bodies.append(body)
            return completion(text="合成响应")
        session = model.Model(self.client(transport), "synthetic-model")
        for role in agents.AGENTS.values():
            with self.subTest(role=role.name):
                session.ask(role, [{"role": "user", "content": "合成问题"}])
        self.assertEqual(len(bodies), 4)

    def test_reserved_summary_sends_no_tools_through_real_sdk(self):
        bodies = []
        def transport(request):
            body = json.loads(request.content)
            check_request(self, body)
            bodies.append(body)
            if len(bodies) == 1:
                return completion("transfer_to_run", {"question": "运行状态", "scope": "."})
            if len(bodies) == 2:
                return completion("inspect_job", {"job_id": "73101"})
            if len(bodies) == 3:
                data = json.loads(next(message["content"] for message in reversed(body["messages"])
                                       if message["role"] == "tool"))
                return completion("transfer_to_manager", {"summary": "任务失败，产物不能证明成功",
                                  "evidence_ids": data["evidence_ids"], "gaps": []})
            self.assertEqual(len(bodies), 4)
            self.assertFalse(body.get("tools"))
            self.assertIn("仅汇总", json.dumps(body, ensure_ascii=False))
            return completion(text="依据已交付材料，任务失败，其他部分尚未核验。")
        session = model.Model(self.client(transport), "synthetic-model")
        root = Path(__file__).resolve().parents[1] / "examples/slurm"
        ctx = agent_loop.run(root, "运行状态", session.decide, steps=4)
        self.assertEqual(len(bodies), 4)
        self.assertEqual(ctx["active_agent"], "Manager")
        self.assertIn("未完成", ctx["stop"])

    def test_real_sdk_manager_run_manager_with_actual_sample_tools(self):
        bodies, sizes, events = [], [], []
        def transport(request):
            body = json.loads(request.content)
            check_request(self, body)
            bodies.append(body)
            sizes.append(len(request.content))
            number = len(bodies)
            if number == 1:
                return completion("transfer_to_run", {"question": "核验任务失败原因", "scope": "."})
            if number == 2:
                self.assertFalse(any(message.get("tool_calls") or message["role"] == "tool"
                                     for message in body["messages"]))
                self.assertIn("核验任务失败原因", json.dumps(body, ensure_ascii=False))
                return completion("inspect_job", {"job_id": "73101"})
            if number == 3:
                result = json.loads(next(message["content"] for message in reversed(body["messages"])
                                         if message["role"] == "tool"))
                self.assertTrue(result["ok"])
                self.assertEqual(result["data"]["run_status"], "失败")
                return completion("transfer_to_manager", {"summary": "核验失败，残留产物不证明成功",
                                  "evidence_ids": result["evidence_ids"], "gaps": []})
            self.assertEqual(number, 4)
            return completion(text="任务失败，残留产物不能证明成功。")
        session = model.Model(self.client(transport), "synthetic-model", events.append)
        root = Path(__file__).resolve().parents[1] / "examples/slurm"
        with patch("model.read_settings", side_effect=AssertionError("不能读取配置")), \
             patch("subprocess.run", side_effect=AssertionError("不能执行科研脚本")):
            ctx = session.run(root, "核验该任务失败原因")
        self.assertEqual(ctx["active_agent"], "Manager")
        self.assertEqual(len(ctx["runs"]), 1)
        self.assertEqual([(event["role"], event["target"]) for event in events if event["action"] == "handoff"],
                         [("Manager", "Run"), ("Run", "Manager")])
        self.assertEqual(session.stats["calls"], 4)
        # 仅对这个固定合成场景检查异常膨胀，不据此承诺任意真实项目的大小。
        self.assertLess(sizes[1], 20000)
        for body in bodies:
            self.assertNotIn("synthetic-test-key", json.dumps(body))
        print("\n合成请求诊断（字节，不是 Token）：" + json.dumps(sizes))

    def test_projection_keeps_own_batch_and_hides_foreign_pairs_without_mutation(self):
        history = [{"role": "user", "content": "原始问题"},
                   {"role": "assistant", "sender": "Manager", "tool_calls": [
                       {"id": "foreign", "type": "function", "function": {"name": "transfer_to_run",
                        "arguments": '{"question":"核验运行","scope":"."}'}}]},
                   {"role": "tool", "tool_call_id": "foreign", "content": '{"private":"FOREIGN_RAW"}'},
                   {"role": "assistant", "sender": "Run", "tool_calls": [
                       {"id": name, "type": "function", "function": {"name": "read_file",
                        "arguments": json.dumps({"path": "logs/" + name + ".err"})}}
                       for name in ("a", "b")]},
                   *[{"role": "tool", "tool_call_id": name, "content": '{"ok":true}'} for name in ("a", "b")]]
        before = json.dumps(history)
        with tempfile.TemporaryDirectory() as folder:
            ctx = agent_state.start(Path(folder).resolve(), "原始问题", "测试", 20)
            ctx["active_agent"] = "Run"
            ctx["task"].append({"role": "Run", "question": "核验运行", "scope": "."})
            messages = model_messages.prepare(history, ctx)
        self.assertNotIn("FOREIGN_RAW", json.dumps(messages))
        calls = [call for message in messages for call in message.get("tool_calls", [])]
        self.assertEqual([call["id"] for call in calls], ["a", "b"])
        self.assertEqual([message["tool_call_id"] for message in messages if message["role"] == "tool"], ["a", "b"])
        self.assertEqual(json.loads(calls[0]["function"]["arguments"]), {"path": "logs/a.err"})
        self.assertIn("核验运行", json.dumps(messages, ensure_ascii=False))
        self.assertEqual(json.dumps(history), before)

    def test_run_read_timeout_happens_after_valid_handoff_request(self):
        count = 0
        def transport(request):
            nonlocal count
            count += 1
            body = json.loads(request.content)
            check_request(self, body)
            if count == 1:
                return completion("transfer_to_run", {"question": "核验运行", "scope": "."})
            raise httpx.ReadTimeout("synthetic timeout", request=request)
        session = model.Model(self.client(transport), "synthetic-model")
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(model.ModelRequestError) as caught:
                session.run(Path(folder).resolve(), "合成问题")
        self.assertEqual(count, 2)
        self.assertEqual(caught.exception.detail["timeout_phase"], "read")
        self.assertEqual(caught.exception.detail["agent"], "Run")
        self.assertEqual(caught.exception.context["active_agent"], "Run")
        self.assertEqual(caught.exception.context["observations"], [])


if __name__ == "__main__":
    unittest.main()
