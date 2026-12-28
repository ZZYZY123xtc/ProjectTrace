"""目录切换只用临时项目、本地 HTTP 和假模型；不访问真实科研目录。"""
import http.client
import json
import runpy
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

from openai.types.chat import ChatCompletionMessage

import scanner
import ui
from test_stage_three import FakeSession


class ProjectSwitchTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.parent = Path(folder.name).resolve()
        self.first, self.second = self.parent / "first", self.parent / "second"
        for root in (self.first, self.second):
            root.mkdir()
        (self.first / "first.R").write_text("x <- 1\n", encoding="utf-8")
        (self.second / "second.R").write_text("y <- 2\n", encoding="utf-8")
        for item in (patch.object(scanner, "OUTPUT", self.parent / "reports"),
                     patch("model.read_settings", side_effect=AssertionError("不能读取真实配置"))):
            item.start()
            self.addCleanup(item.stop)

    def start(self, factory=None, selected=True):
        app = ui.server(self.first if selected else None, 0, True,
                        factory or Mock(side_effect=AssertionError("切换不能准备模型")))
        thread = threading.Thread(target=app.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        def close():
            app.shutdown()
            app.server_close()
            thread.join(3)
        self.addCleanup(close)
        return app

    def request(self, app, endpoint, payload, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", app.server_port, timeout=6)
        self.addCleanup(conn.close)
        fields = {"Content-Type": "application/json", "Origin": "http://" + app.host}
        fields.update(headers or {})
        conn.request("POST", endpoint, json.dumps(payload).encode(), fields)
        return conn.getresponse()

    def switch(self, app, path=None, **extra):
        payload = {"path": str(path or self.second), "confirmed": True, "project_version": 1}
        payload.update(extra)
        response = self.request(app, "/project", payload)
        return response.status, json.loads(response.read())

    def test_start_without_directory_waits_for_web_selection_without_scanning(self):
        with patch("tools.new_context", side_effect=AssertionError("不能默认选择或扫描目录")):
            app = self.start(selected=False)
            response = self.request(app, "/status", {})
            self.assertEqual(response.status, 200)
            status = json.loads(response.read())
            self.assertFalse(status["project_selected"])
            self.assertIsNone(app.root)
            for endpoint in ("/ask", "/ask/stream", "/overview"):
                response = self.request(app, endpoint, {"question": "文件", "confirmed": True, "project_version": 1})
                self.assertEqual(response.status, 400)
                self.assertIn("先在网页选择", json.loads(response.read())["error"])
            self.assertEqual(app.active_requests, 0)
            app.model_factory.assert_not_called()
        code, selected = self.switch(app)
        self.assertEqual(code, 200)
        self.assertTrue(selected["project_selected"])
        with ui.project_access(app, 2) as root:
            self.assertEqual(root, self.second)

    def test_cli_can_start_without_positional_root(self):
        with patch("sys.argv", ["ui.py", "--port", "8767"]), \
             patch("http.server.ThreadingHTTPServer") as constructor, \
             patch("tools.new_context", side_effect=AssertionError("启动不能选默认项目")), \
             patch("builtins.print"):
            app = constructor.return_value
            app.server_port = 8767
            app.__enter__.return_value = app
            runpy.run_path(ui.__file__, run_name="__main__")
        self.assertIsNone(app.root)
        self.assertFalse(app.allow_model)
        app.serve_forever.assert_called_once()

    def test_switch_does_not_scan_prepare_model_or_write_project(self):
        app = self.start()
        with patch("project_files.walk", side_effect=AssertionError("切换不能扫描文件")):
            status, body = self.switch(app, '"' + str(self.second) + '"')
        self.assertEqual(status, 200)
        self.assertEqual(body["project"], "second")
        self.assertEqual(body["project_version"], 2)
        self.assertEqual(app.root, self.second)
        self.assertNotIn(str(self.parent), json.dumps(body))
        self.assertEqual(list(self.first.iterdir()), [self.first / "first.R"])
        self.assertEqual(list(self.second.iterdir()), [self.second / "second.R"])
        app.model_factory.assert_not_called()
        self.assertFalse((self.parent / "reports").exists())

    def test_invalid_paths_and_payloads_preserve_old_root(self):
        app = self.start()
        for fields in ({"path": "relative"}, {"path": str(self.parent / "missing")},
                       {"path": str(self.first / "first.R")}, {"path": self.parent.anchor},
                       {"path": str(self.parent)}, {"confirmed": False},
                       {"project_version": None}, {"project_version": True},
                       {"extra": "unwanted"}, {"path": "\\\\server\\share\\project"}):
            with self.subTest(fields=fields):
                status, body = self.switch(app, **fields)
                self.assertEqual(status, 400, body)
                self.assertEqual(app.root, self.first)
                self.assertEqual(app.project_version, 1)
                self.assertNotIn(str(self.parent), json.dumps(body))

    def test_host_origin_and_confirmation_are_required(self):
        app = self.start()
        payload = {"path": str(self.second), "confirmed": True, "project_version": 1}
        for headers in ({"Origin": "http://other.invalid"}, {"Host": "other.invalid"}):
            response = self.request(app, "/project", payload, headers)
            self.assertEqual(response.status, 403)
            response.read()
        response = self.request(app, "/project", {"path": str(self.second)})
        self.assertEqual(response.status, 400)
        response.read()
        self.assertEqual(app.root, self.first)

    def test_old_tab_cannot_ask_or_switch_after_project_changes(self):
        app = self.start()
        self.assertEqual(self.switch(app)[0], 200)
        for endpoint in ("/ask", "/ask/stream"):
            response = self.request(app, endpoint, {"question": "旧目录问题", "confirmed": True, "project_version": 1})
            self.assertEqual(response.status, 400)
            self.assertIn("目录已经变化", json.loads(response.read())["error"])
        status, _ = self.switch(app, self.first)
        self.assertEqual(status, 400)
        self.assertEqual(app.root, self.second)
        app.model_factory.assert_not_called()

    def test_active_stream_blocks_switch_and_uses_original_root_until_saved(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        roots = []
        def factory(root, question, on_event):
            roots.append(root)
            def choose(agent, history, ctx):
                if not ctx["observations"]:
                    entered.set()
                    if not release.wait(4):
                        raise TimeoutError("synthetic test gate")
                    return "search_files", {"extension": ".r"}
                return ChatCompletionMessage(role="assistant", content="合成文件调查结束")
            return FakeSession(choose, on_event), question
        app = self.start(factory)
        completed = threading.Event()
        access = ui.project_access
        @contextmanager
        def tracked_access(app, version=None):
            try:
                with access(app, version) as root:
                    yield root
            finally:
                completed.set()
        tracking = patch("ui.project_access", tracked_access)
        tracking.start()
        self.addCleanup(tracking.stop)
        response = self.request(app, "/ask/stream", {"question": "文件", "confirmed": True, "project_version": 1})
        self.assertTrue(entered.wait(1))
        status, body = self.switch(app)
        self.assertEqual(status, 409)
        self.assertIn("正在进行", body["error"])
        self.assertEqual(app.root, self.first)
        release.set()
        events = [json.loads(line) for line in response.read().splitlines()]
        self.assertEqual(events[-1]["action"], "result")
        evidence = json.dumps(events[-1]["result"]["record"]["evidence"])
        self.assertIn("first.R", evidence)
        self.assertNotIn("second.R", evidence)
        self.assertEqual(roots, [self.first])
        self.assertTrue(completed.wait(1))
        self.assertEqual(self.switch(app)[0], 200)

    def test_overview_scope_and_failed_preflight_release_project_lease(self):
        app = self.start(Mock(side_effect=ValueError("合成预检失败")))
        response = self.request(app, "/ask/stream", {"question": "文件", "confirmed": True, "project_version": 1})
        self.assertEqual(response.status, 400)
        response.read()
        with ui.project_access(app, 1) as root:
            self.assertEqual(root, self.first)
            status, _ = self.switch(app)
            self.assertEqual(status, 409)
        self.assertEqual(self.switch(app)[0], 200)


if __name__ == "__main__":
    unittest.main()
