"""模型失败诊断：SDK 替身和本地 HTTP，不读取配置、不发起真实模型请求。"""
import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from openai import OpenAI, APIConnectionError, APITimeoutError, APIStatusError
import agents
import model
import scanner
import ui


class ModelErrorTests(unittest.TestCase):
    def test_timeout_phase_only_uses_exception_types(self):
        request = httpx.Request("POST", "https://synthetic.invalid/v1/chat/completions")
        for kind, phase, expected in [
                (httpx.ConnectTimeout, "connect", "连接模型服务"),
                (httpx.ReadTimeout, "read", "返回数据"),
                (httpx.WriteTimeout, "write", "发送请求"),
                (httpx.PoolTimeout, "pool", "连接池")]:
            with self.subTest(phase=phase):
                wrapped = APITimeoutError(request)
                wrapped.__cause__ = kind("PRIVATE_TIMEOUT_CAUSE", request=request)
                detail = model.diagnostic(None, agents.manager_agent, 1, wrapped)
                self.assertEqual(detail["timeout_phase"], phase)
                self.assertIn(expected, model.failure_message(detail))
                self.assertNotIn("PRIVATE_TIMEOUT_CAUSE", json.dumps(detail))
                self.assertNotIn("synthetic.invalid", json.dumps(detail))
        unknown = APITimeoutError(request)
        self.assertEqual(model.timeout_phase(unknown), "unknown")

    def test_configured_timeout_and_cfff_direct_connection(self):
        def fake_client(**kwargs):
            return SimpleNamespace(timeout=kwargs["timeout"], close=lambda: None)
        with patch("model.read_settings", return_value=(
                "http://console.cfff.fudan.edu.cn/token/v1", "synthetic-model", "synthetic-key")), \
             patch("model.httpx.Client") as http_client, \
             patch("model.OpenAI", side_effect=fake_client) as sdk:
            session = model.configured(read_timeout=120)
        timeout = sdk.call_args.kwargs["timeout"]
        self.assertIs(timeout, http_client.call_args.kwargs["timeout"])
        self.assertEqual((timeout.connect, timeout.read, timeout.write, timeout.pool), (10, 120, 10, 10))
        self.assertFalse(http_client.call_args.kwargs["trust_env"])
        self.assertFalse(http_client.call_args.kwargs["follow_redirects"])
        self.assertEqual(sdk.call_args.kwargs["max_retries"], 0)
        self.assertEqual(session.stats["timeouts"]["read"], 120)

    def test_invalid_read_timeout_fails_before_loading_configuration(self):
        with patch("model.read_settings", side_effect=AssertionError("无效超时不能读取配置")):
            for value in (0, 301, True, "120", 1.5, None):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    model.configured(read_timeout=value)
        self.assertEqual(model.request_timeout().read, 45)

    def test_server_read_timeout_reaches_request_factory(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            with patch("model.prepare", return_value=("synthetic-session", "合成问题")) as prepare:
                with ui.server(root, 0, False, read_timeout=120) as app:
                    self.assertEqual(app.model_factory(root, "合成问题", None), ("synthetic-session", "合成问题"))
                prepare.assert_called_once_with(root, "合成问题", None, read_timeout=120)

    def test_mock_sdk_read_timeout_records_limit_and_does_not_retry(self):
        requests = []
        def transport(request):
            requests.append(request.method)
            raise httpx.ReadTimeout("PRIVATE_TIMEOUT_CAUSE", request=request)
        timeout = model.request_timeout(120)
        with OpenAI(base_url="https://synthetic.invalid/v1", api_key="synthetic-test-key",
                    max_retries=0, timeout=timeout, http_client=httpx.Client(
                        transport=httpx.MockTransport(transport), trust_env=False, timeout=timeout)) as client:
            session = model.Model(client, "synthetic-model")
            with self.assertRaises(model.ModelRequestError) as caught:
                session.ask(agents.manager_agent, [{"role": "user", "content": "合成提问"}])
        detail = caught.exception.detail
        self.assertEqual(detail["timeout_phase"], "read")
        self.assertEqual(detail["timeouts"]["read"], 120)
        self.assertEqual(requests, ["POST"])
        self.assertEqual(session.stats["calls"], 1)
        self.assertIn("返回数据", ui.public_error(caught.exception))
        self.assertNotIn("PRIVATE_TIMEOUT_CAUSE", json.dumps(detail))

    def test_http_errors_keep_status_and_only_whitelisted_metadata(self):
        for status in (400, 401, 403, 404, 422, 429, 500):
            with self.subTest(status=status):
                request = httpx.Request("POST", "https://synthetic.invalid/v1/chat/completions")
                response = httpx.Response(status, request=request)
                error = APIStatusError("PRIVATE_GATEWAY_BODY", response=response,
                                       body={"message": "PRIVATE_GATEWAY_BODY",
                                             "code": "invalid_api_key", "param": "tools[0].function.parameters"})
                events = []
                session = model.Model(SimpleNamespace(), "synthetic-model", events.append)
                with patch.object(session.swarm, "get_chat_completion", side_effect=error) as create:
                    with self.assertRaises(model.ModelRequestError) as caught:
                        session.ask(agents.manager_agent, [{"role": "user", "content": "合成提问"}])
                self.assertEqual(create.call_count, 1)
                self.assertEqual(caught.exception.detail["http_status"], status)
                self.assertEqual(caught.exception.detail["parameter"], "tools")
                self.assertIn(f"HTTP {status}", ui.public_error(caught.exception))
                diagnostic = json.dumps({"stats": session.stats, "events": events}, ensure_ascii=False)
                self.assertNotIn("PRIVATE_GATEWAY_BODY", diagnostic)
                self.assertNotIn("synthetic.invalid", diagnostic)

    def test_timeout_and_connection_errors_have_distinct_guidance(self):
        request = httpx.Request("POST", "https://synthetic.invalid/v1/chat/completions")
        for error, expected in [(APITimeoutError(request), "超时"),
                                (APIConnectionError(request=request), "无法连接")]:
            with self.subTest(error=type(error).__name__):
                session = model.Model(SimpleNamespace(), "synthetic-model")
                with patch.object(session.swarm, "get_chat_completion", side_effect=error):
                    with self.assertRaises(model.ModelRequestError) as caught:
                        session.ask(agents.manager_agent, [])
                self.assertIn(expected, ui.public_error(caught.exception))
                self.assertIsNone(caught.exception.detail["http_status"])

    def test_invalid_response_still_has_only_one_retry(self):
        session = model.Model(SimpleNamespace(), "synthetic-model")
        reply = SimpleNamespace(choices=[], usage=None)
        with patch.object(session.swarm, "get_chat_completion", return_value=reply) as create:
            with self.assertRaises(model.ModelRequestError) as caught:
                session.ask(agents.manager_agent, [])
        self.assertEqual(create.call_count, 2)
        self.assertEqual(session.stats["calls"], 2)
        self.assertEqual(caught.exception.detail["error_type"], "ResponseError")
        self.assertEqual(caught.exception.detail["response_issue"], "模型没有返回 choices")

    def test_raw_exception_values_and_unrecognized_metadata_are_never_echoed(self):
        error = TypeError("PRIVATE_LOCAL_ERROR sk-synthetic-private-value")
        error.code = "PRIVATE_ERROR_CODE"
        error.param = "PRIVATE_PARAMETER"
        events = []
        session = model.Model(SimpleNamespace(), "synthetic-model", events.append)
        with patch.object(session.swarm, "get_chat_completion", side_effect=error):
            with self.assertRaises(model.ModelRequestError) as caught:
                session.ask(agents.manager_agent, [])
        detail = caught.exception.detail
        self.assertEqual(detail["error_type"], "TypeError")
        self.assertIsNone(detail["error_code"])
        self.assertIsNone(detail["parameter"])
        serialized = json.dumps([session.stats, events, str(caught.exception)], ensure_ascii=False)
        for marker in ("PRIVATE_LOCAL_ERROR", "sk-synthetic-private-value", "PRIVATE_ERROR_CODE", "PRIVATE_PARAMETER"):
            self.assertNotIn(marker, serialized)

    def test_stream_explains_upstream_401_without_disclosing_response_body(self):
        with tempfile.TemporaryDirectory() as folder:
            parent = Path(folder).resolve()
            root = parent / "project"
            root.mkdir()
            (root / "a.R").write_text("x <- 1\n", encoding="utf-8")
            requests, sessions = [], []
            def transport(request):
                requests.append(request.method)
                return httpx.Response(401, json={"error": {"message": "PRIVATE_GATEWAY_BODY",
                                      "code": "invalid_api_key", "param": "model"}})
            def factory(root, question, on_event):
                client = OpenAI(base_url="https://synthetic.invalid/v1", api_key="synthetic-test-key",
                                max_retries=0, http_client=httpx.Client(
                                    transport=httpx.MockTransport(transport), trust_env=False))
                session = model.Model(client, "synthetic-model", on_event)
                sessions.append(session)
                return session, question
            with patch.object(scanner, "OUTPUT", parent / "reports"), \
                 patch("model.read_settings", side_effect=AssertionError("不能读取真实配置")):
                app = ui.server(root, 0, True, factory)
                thread = threading.Thread(target=app.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
                thread.start()
                connection = http.client.HTTPConnection("127.0.0.1", app.server_port, timeout=5)
                try:
                    connection.request("POST", "/ask/stream",
                                       json.dumps({"question": "有哪些 R 文件？", "confirmed": True}).encode(),
                                       {"Origin": "http://" + app.host, "Content-Type": "application/json"})
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    raw = response.read().decode("utf-8")
                    events = [json.loads(line) for line in raw.splitlines()]
                    self.assertEqual(events[-1]["action"], "error")
                    self.assertIn("HTTP 401", events[-1]["error"])
                    self.assertIn("鉴权", events[-1]["error"])
                    failure = events[-1]["result"]["record"]["failure"]
                    self.assertEqual(failure["error_type"], "AuthenticationError")
                    self.assertEqual(failure["http_status"], 401)
                    self.assertEqual(failure["error_code"], "invalid_api_key")
                    self.assertEqual(requests, ["POST"])
                    self.assertTrue(list((parent / "reports").glob("agents_*.json")))
                    for marker in ("PRIVATE_GATEWAY_BODY", "synthetic-test-key", "synthetic.invalid"):
                        self.assertNotIn(marker, raw)
                finally:
                    connection.close()
                    app.shutdown()
                    app.server_close()
                    thread.join(3)
                    for session in sessions:
                        session.close()


if __name__ == "__main__":
    unittest.main()
