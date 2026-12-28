"""第三阶段：真实回环 HTTP、官方 Swarm、注入决策；不读取配置或调用真实模型。"""
import http.client
import json
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from openai.types.chat import ChatCompletionMessage
import agent_loop
import agents
import model
import offline
import scanner
import tools
import ui
from events import ClientDisconnected, event_sink


class FakeSession:
    def __init__(self, provider, on_event):
        self.provider = provider
        self.events = event_sink(on_event)
        self.calls = 0
        self.closed = threading.Event()

    def run(self, root, question):
        def decide(agent, history, ctx):
            self.calls += 1
            return self.provider(agent, history, ctx)
        try:
            ctx = agent_loop.run(root, question, decide, on_event=self.events)
        except Exception as error:
            if getattr(error, "context", None) is not None:
                error.context["usage"] = {"calls": self.calls}
            raise
        ctx["usage"] = {"calls": self.calls}
        return ctx

    def close(self):
        self.closed.set()


class StageThreeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name).resolve()
        self.root = self.folder / "project"
        self.root.mkdir()
        (self.root / "a.R").write_text("x <- 1\n", encoding="utf-8")
        (self.root / "b.R").write_text("y <- 2\n", encoding="utf-8")
        self.output = self.folder / "reports"
        self.output_patch = patch.object(scanner, "OUTPUT", self.output)
        self.output_patch.start()
        self.addCleanup(self.output_patch.stop)
        self.sessions = []

    def factory(self, provider):
        def create(root, question, on_event):
            session = FakeSession(provider, on_event)
            self.sessions.append(session)
            return session, question
        return create

    def listing(self, agent, history, ctx):
        if not ctx["observations"]:
            return "search_files", {"extension": ".r"}
        return ChatCompletionMessage(role="assistant", content="共有 2 个 R 文件。" + ctx["question"])

    def start_server(self, factory=None, online=True):
        app = ui.server(self.root, 0, online, factory or self.factory(self.listing))
        thread = threading.Thread(target=app.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        def close():
            app.shutdown()
            app.server_close()
            thread.join(3)
        self.addCleanup(close)
        return app

    def request(self, app, path, data, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", app.server_port, timeout=5)
        self.addCleanup(connection.close)
        request_headers = {"Content-Type": "application/json", "Origin": "http://" + app.host}
        request_headers.update(headers or {})
        connection.request("POST", path, json.dumps(data, ensure_ascii=False).encode("utf-8"), request_headers)
        return connection, connection.getresponse()

    def payload(self, question="合成调查"):
        return {"question": question, "confirmed": True}

    def read_events(self, response):
        result = []
        while True:
            line = response.readline()
            if not line:
                break
            result.append(json.loads(line))
        return result

    def test_stream_flushes_before_final_answer_exists(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        def choose(agent, history, ctx):
            if not ctx["observations"]:
                return "search_files", {"extension": ".r"}
            entered.set()
            if not release.wait(4):
                raise TimeoutError("test gate")
            return ChatCompletionMessage(role="assistant", content="已完成合成调查")
        app = self.start_server(self.factory(choose))
        _, response = self.request(app, "/ask/stream", self.payload())
        self.assertEqual(response.status, 200)
        self.assertIsNone(response.getheader("Content-Length"))
        self.assertIn("application/x-ndjson", response.getheader("Content-Type"))
        received = []
        while not any(e["action"] == "tool" and e["status"] == "completed" for e in received):
            received.append(json.loads(response.readline()))
        self.assertTrue(entered.wait(1))
        self.assertFalse(any(e["action"] in {"result", "error"} for e in received))
        self.assertFalse(self.output.exists())
        release.set()
        received.extend(self.read_events(response))
        self.assertEqual(received[-1]["action"], "result")
        self.assertEqual([e["seq"] for e in received], list(range(1, len(received) + 1)))
        for event in received:
            self.assertTrue({"seq", "role", "action", "tool", "status", "target", "ms",
                             "evidence_ids", "summary"}.issubset(event))

    def test_legacy_ask_keeps_shape_but_does_not_send_raw_context(self):
        app = self.start_server()
        _, response = self.request(app, "/ask", {"question": "旧客户端", "mode": "model"})
        result = json.loads(response.read())
        self.assertEqual(response.status, 200)
        self.assertEqual(set(result), {"record", "markdown", "name"})
        self.assertIn("共有 2 个", result["record"]["answer"])
        self.assertTrue((self.output / (result["name"] + ".json")).is_file())
        self.assertTrue((self.output / (result["name"] + ".md")).is_file())
        for key in ("root", "messages", "observations", "code", "runs", "trace", "task"):
            self.assertNotIn(key, result["record"])

    def test_invalid_request_and_missing_configuration_fail_before_stream(self):
        app = self.start_server(factory=Mock(side_effect=ValueError("请配置 OPENAI_MODEL")))
        _, response = self.request(app, "/ask/stream", self.payload())
        self.assertEqual(response.status, 400)
        self.assertIn("application/json", response.getheader("Content-Type"))
        self.assertIn("请配置", json.loads(response.read())["error"])
        for payload in ({"question": "", "confirmed": True}, {"question": "未确认"},
                        {"question": "旧模式", "mode": "offline", "confirmed": True}):
            with self.subTest(payload=payload):
                with patch.object(app, "model_factory", Mock(side_effect=AssertionError("无效请求不应准备模型"))):
                    _, response = self.request(app, "/ask/stream", payload)
                    self.assertEqual(response.status, 400)
                    response.read()

    def test_default_server_and_cli_never_silently_enable_model(self):
        app = self.start_server(online=False)
        with patch.object(app, "model_factory", Mock(side_effect=AssertionError("未授权联网"))):
            _, response = self.request(app, "/ask/stream", self.payload())
            self.assertEqual(response.status, 400)
            self.assertIn("--allow-model", json.loads(response.read())["error"])
        import main
        for options in ([], ["--mode", "model"]):
            with patch.object(sys, "argv", ["main.py", str(self.root), "--ask", "调查"] + options), \
                 patch("model.run", side_effect=AssertionError("未确认联网")):
                with self.assertRaises(SystemExit):
                    main.main()
        with self.assertRaises(ValueError):
            agent_loop.run(self.root, "未指定决策源")
        self.assertFalse(hasattr(offline, "decide"))

    def test_missing_real_configuration_does_not_construct_sdk_or_open_stream(self):
        with patch("model.read_settings", return_value=("", "", "")), \
             patch("model.OpenAI", side_effect=AssertionError("配置缺失不应构造客户端")):
            app = self.start_server(factory=model.prepare)
            _, response = self.request(app, "/ask/stream", self.payload())
            self.assertEqual(response.status, 400)
            self.assertIn("application/json", response.getheader("Content-Type"))
            self.assertIn("OPENAI_API_KEY", json.loads(response.read())["error"])

    def test_host_origin_request_length_and_paths_still_restricted(self):
        app = self.start_server()
        for headers, expected in [({"Host": "untrusted.invalid"}, 403),
                                  ({"Origin": "http://untrusted.invalid"}, 403),
                                  ({"Content-Type": "text/plain"}, 400)]:
            _, response = self.request(app, "/ask/stream", self.payload(), headers)
            self.assertEqual(response.status, expected)
            response.read()
        _, response = self.request(app, "/ask/stream", self.payload("x" * 9000))
        self.assertEqual(response.status, 400)
        response.read()
        _, response = self.request(app, "/ask/stream", self.payload("读取 C:/outside/private.R"))
        self.assertEqual(response.status, 400)
        response.read()
        connection = http.client.HTTPConnection("127.0.0.1", app.server_port, timeout=5)
        self.addCleanup(connection.close)
        connection.request("GET", "/../settings.py")
        self.assertEqual(connection.getresponse().status, 404)
        self.assertEqual(self.sessions, [])

    def test_tool_failure_is_live_and_not_reported_as_success(self):
        def choose(agent, history, ctx):
            if not ctx["observations"]:
                return "search_files", {"path": "missing"}
            return ChatCompletionMessage(role="assistant", content="没有取得观察")
        # 前置拒绝不会产生观察，因此用历史中的失败记录决定下一步。
        def correction(agent, history, ctx):
            if not ctx["history"]:
                return choose(agent, history, ctx)
            return ChatCompletionMessage(role="assistant", content="尚未取得文件证据")
        app = self.start_server(self.factory(correction))
        _, response = self.request(app, "/ask/stream", self.payload())
        events = self.read_events(response)
        failed = [e for e in events if e["action"] == "tool" and e["status"] == "failed"]
        self.assertEqual(len(failed), 1)
        self.assertFalse(any(e["action"] == "handoff" for e in events))
        self.assertFalse(any(e["action"] == "tool" and e["status"] == "completed" for e in events))

    def test_business_tool_error_keeps_earlier_success(self):
        def choose(agent, history, ctx):
            if agent.name == "Manager" and not ctx["task"]:
                return "transfer_to_run", {"question": "核验不存在的任务", "scope": "."}
            if agent.name == "Run" and not ctx["observations"]:
                return "inspect_job", {"job_id": "999"}
            if agent.name == "Run":
                return "transfer_to_manager", {"summary": "任务缺证", "evidence_ids": [], "gaps": ["没有该任务记录"]}
            return ChatCompletionMessage(role="assistant", content="任务运行无法确认")
        app = self.start_server(self.factory(choose))
        _, response = self.request(app, "/ask/stream", self.payload())
        events = self.read_events(response)
        job = [e["status"] for e in events if e["tool"] == "inspect_job" and e["action"] == "tool"]
        self.assertEqual(job, ["started", "failed"])
        self.assertEqual([(e["role"], e["target"]) for e in events if e["action"] == "handoff"],
                         [("Manager", "Run"), ("Run", "Manager")])
        self.assertEqual(events[-1]["action"], "result")

    def test_model_failure_ends_stream_once_with_saved_partial_result(self):
        def choose(agent, history, ctx):
            if not ctx["observations"]:
                return "search_files", {"extension": ".r"}
            raise RuntimeError("PRIVATE_RAW_MODEL_DETAIL")
        app = self.start_server(self.factory(choose))
        _, response = self.request(app, "/ask/stream", self.payload())
        raw = response.read().decode("utf-8")
        events = [json.loads(line) for line in raw.splitlines()]
        self.assertEqual(events[-1]["action"], "error")
        self.assertEqual(sum(e["action"] == "error" for e in events), 1)
        self.assertNotIn("HTTP/1.1", raw)
        self.assertNotIn("PRIVATE_RAW_MODEL_DETAIL", raw)
        self.assertTrue(events[-1]["result"]["record"]["evidence"])
        self.assertTrue(any(e["action"] == "tool" and e["status"] == "completed" for e in events))
        self.assertTrue(list(self.output.glob("agents_*.json")))

    def test_failed_handoff_is_not_displayed_as_success(self):
        def choose(agent, history, ctx):
            if not ctx["history"]:
                return "transfer_to_code", {"question": "越界派单", "scope": "../outside"}
            return ChatCompletionMessage(role="assistant", content="派单未执行")
        app = self.start_server(self.factory(choose))
        _, response = self.request(app, "/ask/stream", self.payload())
        events = self.read_events(response)
        self.assertFalse(any(e["action"] == "handoff" for e in events))
        self.assertFalse(any(e["role"] == "Code" for e in events))

    def test_six_real_handoffs_emit_exact_targets_once(self):
        (self.root / "report.md").write_text("[结果](missing.csv)\n", encoding="utf-8")
        plan = iter([
            ("Manager", "transfer_to_code", {"question": "代码设计", "scope": "."}),
            ("Code", "read_file", {"path": "a.R"}),
            ("Code", "transfer_to_manager", None),
            ("Manager", "transfer_to_run", {"question": "实际运行", "scope": "."}),
            ("Run", "inspect_runs", {}),
            ("Run", "transfer_to_manager", None),
            ("Manager", "transfer_to_trace", {"question": "报告来源", "scope": "."}),
            ("Trace", "trace_report", {"report": "report.md"}),
            ("Trace", "transfer_to_manager", None),
            ("Manager", None, None),
        ])
        def choose(agent, history, ctx):
            role, name, args = next(plan)
            self.assertEqual(agent.name, role)
            if name is None:
                return ChatCompletionMessage(role="assistant", content="运行记录缺失，报告来源尚未确认")
            if args is None:
                ids = [key for obs in ctx["observations"][ctx["assignment_start"]:]
                       if obs["result"]["ok"] for key in obs["result"]["evidence_ids"]]
                args = {"summary": "本岗已交付", "evidence_ids": ids,
                        "gaps": [] if ids else ["缺少本岗可核实材料"]}
            return name, args
        app = self.start_server(self.factory(choose))
        _, response = self.request(app, "/ask/stream", self.payload())
        events = self.read_events(response)
        pairs = [(e["role"], e["target"]) for e in events if e["action"] == "handoff"]
        self.assertEqual(pairs, [("Manager", "Code"), ("Code", "Manager"),
                                 ("Manager", "Run"), ("Run", "Manager"),
                                 ("Manager", "Trace"), ("Trace", "Manager")])
        self.assertEqual(events[-1]["action"], "result")

    def test_progress_does_not_send_source_parameters_or_credentials(self):
        (self.root / "a.R").write_text('private_marker <- "RAW_SOURCE_MARKER"\n', encoding="utf-8")
        def choose(agent, history, ctx):
            if agent.name == "Manager" and not ctx["task"]:
                return "transfer_to_code", {"question": "源码片段", "scope": "."}
            if agent.name == "Code" and not ctx["observations"]:
                return "read_file", {"path": "a.R"}
            if agent.name == "Code":
                return "transfer_to_manager", {"summary": "已读源码", "evidence_ids": ["E0001"], "gaps": []}
            return ChatCompletionMessage(role="assistant", content="该脚本包含一个静态赋值 [E0001]")
        app = self.start_server(self.factory(choose))
        _, response = self.request(app, "/ask/stream", self.payload())
        raw = response.read().decode("utf-8")
        events = [json.loads(line) for line in raw.splitlines()]
        self.assertNotIn("RAW_SOURCE_MARKER", raw)
        self.assertNotIn(str(self.root), raw)
        self.assertNotIn("arguments", raw)
        self.assertTrue(any(e["action"] == "tool" and "a.R" in e["summary"] for e in events))
        self.assertFalse(any(e["role"] in {"Run", "Trace"} for e in events))
        local = json.loads(next(self.output.glob("agents_*.json")).read_text(encoding="utf-8"))
        self.assertIn("RAW_SOURCE_MARKER", json.dumps(local))

    def test_client_disconnect_stops_next_decisions_and_closes_session(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        def choose(agent, history, ctx):
            if not ctx["observations"]:
                return "search_files", {"extension": ".r"}
            entered.set()
            if not release.wait(4):
                raise TimeoutError("test gate")
            return "list_directory", {}
        app = self.start_server(self.factory(choose))
        sock = socket.create_connection(("127.0.0.1", app.server_port), timeout=5)
        stream = sock.makefile("rb")
        body = json.dumps(self.payload()).encode()
        headers = (f"POST /ask/stream HTTP/1.1\r\nHost: {app.host}\r\nOrigin: http://{app.host}\r\n"
                   f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n").encode()
        try:
            sock.sendall(headers + body)
            self.assertIn(b"200", stream.readline())
            for _ in range(50):
                header = stream.readline()
                self.assertTrue(header, "服务端在响应头完成前断开")
                if header == b"\r\n":
                    break
            else:
                self.fail("响应头未终止")
            while True:
                event = json.loads(stream.readline())
                if event["action"] == "tool" and event["status"] == "completed":
                    break
            self.assertTrue(entered.wait(1))
            sock.shutdown(socket.SHUT_RDWR)
        finally:
            stream.close()
            sock.close()
            release.set()
        self.assertTrue(self.sessions[0].closed.wait(5))
        self.assertEqual(self.sessions[0].calls, 2)
        local = json.loads(next(self.output.glob("agents_*.json")).read_text(encoding="utf-8"))["agents"]
        self.assertEqual(len(local["observations"]), 1)
        self.assertIn("中断", local["stop"])

    def test_two_http_investigations_have_isolated_sequences_and_evidence(self):
        (self.root / "only_alpha.R").write_text("alpha <- 1\n", encoding="utf-8")
        (self.root / "only_beta.R").write_text("beta <- 1\n", encoding="utf-8")
        barrier = threading.Barrier(2)
        def choose(agent, history, ctx):
            if not ctx["observations"]:
                barrier.wait(4)
                return "search_files", {"name": "only_" + ctx["question"]}
            return ChatCompletionMessage(role="assistant", content="完成 " + ctx["question"])
        app = self.start_server(self.factory(choose))
        results, errors = {}, []
        def query(name):
            connection = http.client.HTTPConnection("127.0.0.1", app.server_port, timeout=5)
            try:
                connection.request("POST", "/ask/stream", json.dumps(self.payload(name)).encode(),
                                   {"Origin": "http://" + app.host, "Content-Type": "application/json"})
                response = connection.getresponse()
                results[name] = self.read_events(response)
            except Exception as error:
                errors.append(error)
            finally:
                connection.close()
        threads = [threading.Thread(target=query, args=(name,)) for name in ("alpha", "beta")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(6)
        self.assertFalse(errors, errors)
        self.assertEqual(set(results), {"alpha", "beta"})
        for name, events in results.items():
            self.assertEqual([e["seq"] for e in events], list(range(1, len(events) + 1)))
            self.assertEqual(events[-1]["action"], "result")
            evidence = json.dumps(events[-1]["result"]["record"]["evidence"])
            self.assertIn("only_" + name, evidence)
            self.assertNotIn("only_" + ("beta" if name == "alpha" else "alpha"), evidence)
        self.assertEqual(len(list(self.output.glob("agents_*.json"))), 2)

    def test_overview_failure_and_no_slurm_do_not_block_status_or_question(self):
        app = self.start_server()
        with patch("ui.overview", side_effect=ValueError("不匹配的日志")):
            _, response = self.request(app, "/overview", {})
            self.assertEqual(response.status, 400)
            response.read()
            _, response = self.request(app, "/status", {})
            self.assertEqual(json.loads(response.read())["model"], True)
            _, response = self.request(app, "/ask/stream", self.payload())
            self.assertEqual(self.read_events(response)[-1]["action"], "result")
        _, response = self.request(app, "/overview", {})
        self.assertEqual(json.loads(response.read())["jobs"], [])

    def test_model_retry_checks_disconnect_before_another_sdk_call(self):
        client = SimpleNamespace()
        observed = []
        def stop(event):
            observed.append(event)
            if event["action"] == "model_request" and event["status"] == "failed":
                raise ClientDisconnected("test")
        session = model.Model(client, "fake", stop)
        reply = SimpleNamespace(choices=[], usage=None)
        with patch.object(session.swarm, "get_chat_completion", return_value=reply) as create:
            with self.assertRaises(ClientDisconnected):
                session.ask(agents.manager_agent, [{"role": "user", "content": "合成问题"}])
        self.assertEqual(create.call_count, 1)
        self.assertEqual(session.stats["calls"], 1)

    def test_callbacks_are_not_stored_in_context_or_serialized(self):
        events = []
        ctx = agent_loop.run(self.root, "调查", self.listing, on_event=events.append)
        json.dumps({key: value for key, value in ctx.items() if key != "root"})
        self.assertNotIn("on_event", ctx)
        self.assertNotIn("events", ctx)
        self.assertTrue(events)

    def test_frontend_stream_parser_in_node(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("未安装 Node；可单独运行 node --test tests/test_stream.cjs")
        result = subprocess.run([node, "--test", str(Path(__file__).with_name("test_stream.cjs"))],
                                capture_output=True, text=True, encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
