"""本机只读调查服务：普通 JSON 与实时 NDJSON 共用校验、执行和保存逻辑。"""
import argparse
import json
import select
import socket
import time
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PureWindowsPath

import jobs
import lineage
import model
import model_messages
import project_files
import report
import tools
import reading
from events import ClientDisconnected, event_sink


class ProjectBusyError(ValueError):
    """活跃请求结束之前不能更换目录。"""


def project_status(app):
    with app.project_lock:
        return {"project": project_files.redact(app.root.name) if app.root is not None else "尚未选择目录",
                "project_selected": app.root is not None, "model": app.allow_model,
                "project_version": app.project_version, "busy": bool(app.active_requests)}


def validate_project_version(app, version):
    if version is not None and (type(version) is not int or version != app.project_version):
        raise ValueError("项目目录已经变化或版本无效，请刷新页面后重新确认发送")


@contextmanager
def project_access(app, version=None):
    """在同一把锁下取得目录快照并登记活跃请求，保证预检、读取与保存使用同一目录。"""
    with app.project_lock:
        validate_project_version(app, version)
        root = app.root
        if root is None:
            raise ValueError("请先在网页选择项目目录，再开始调查或读取详情")
        app.active_requests += 1
    try:
        yield root
    finally:
        with app.project_lock:
            app.active_requests -= 1


def switch_project(app, payload):
    """显式切换仅校验本机目录，不遍历文件、不准备模型、不写入被调查项目。"""
    if set(payload) != {"path", "confirmed", "project_version"} or payload["confirmed"] is not True:
        raise ValueError("请通过目录切换入口明确确认新目录")
    if type(payload["project_version"]) is not int:
        raise ValueError("请先刷新连接状态，再切换项目目录")
    name = payload["path"]
    if type(name) is not str or not 0 < len(name) <= 2000 or "\0" in name:
        raise ValueError("请输入有效的本机目录完整路径")
    name = name.strip()
    if len(name) >= 2 and name[0] == name[-1] == '"':
        name = name[1:-1]
    path = Path(name)
    if not path.is_absolute() or path.parent == path or name.startswith(("\\\\", "//")):
        raise ValueError("请选择本机项目文件夹，不能使用相对路径、网络路径或整块磁盘")
    with app.project_lock:
        validate_project_version(app, payload["project_version"])
        if app.active_requests:
            raise ProjectBusyError("仍有调查或详情读取正在进行，请等待结束后再切换目录")
        try:
            root = tools.new_context(path)["root"]
        except (OSError, ValueError):
            raise ValueError("目录不存在、无法访问，或扫描范围包含工具输出目录；请重新选择项目文件夹") from None
        app.root = root
        app.project_version += 1
    return project_status(app)


def overview(root):
    """实时读取血缘关系，按任务汇总路径、状态和引用行号。"""
    graph = lineage.build_graph(root)
    rows = {}
    for key, node in graph["nodes"].items():
        if node["type"] == "任务":
            rows[key] = {"id": key[4:], "status": node["status"], "refs": [],
                         "issues": node["issues"], "evidence": []}
            for ev in node["evidence"]:
                rows[key]["evidence"].append(f"{ev['file']} · {ev['line']}")
    for edge in graph["edges"]:
        src, dst = edge["from"], edge["to"]
        if dst in rows:
            role = "script" if edge["relation"] == "脚本" else "input"
            rows[dst][role] = graph["nodes"][src]["path"]
            rows[dst][role + "Status"] = edge["verification"]
        elif src in rows:
            rows[src]["output"] = graph["nodes"][dst]["path"]
            rows[src]["outputStatus"] = edge["verification"]
        elif edge["relation"] == "引用" and edge["verification"] == "输出摘要一致":
            for task in edge["candidates"]:
                rows[task]["refs"].append(f"{dst[7:]} · 第 {edge['line']} 行")
    return {"project": root.name, "jobs": list(rows.values()), "issues": graph["issues"]}


def validate_payload(root, payload, allow_model, legacy=False):
    """开流前验证模式、问题和发送确认，不把路径或决策源交给请求方控制。"""
    if not isinstance(payload, dict) or set(payload) - {"question", "mode", "confirmed", "project_version"}:
        raise ValueError("请求仅接受 question、mode、confirmed 和 project_version")
    question = payload.get("question")
    if not isinstance(question, str) or not 0 < len(question.strip()) <= 500:
        raise ValueError("请输入 1 到 500 字的问题")
    if payload.get("mode", "model") != "model":
        raise ValueError("离线演示已移除，请启用真实模型调查")
    if not allow_model:
        raise ValueError("模型未启用，请用 --allow-model 启动本地工作台后再调查")
    # 旧 /ask 客户端已用 mode=model 显式选择发送；新页面必须带 confirmed=true。
    confirmed = payload.get("confirmed") is True or (
        legacy and "confirmed" not in payload and payload.get("mode") == "model")
    if not confirmed:
        raise ValueError("请先确认该项目可向模型发送必要的脱敏片段")
    return model.clean_question(root, question.strip())


def prepare_investigation(root, payload, allow_model, on_event=None, factory=None, legacy=False):
    """预检不会发起模型请求，配置错误在发送流式响应头前返回。"""
    question = validate_payload(root, payload, allow_model, legacy)
    return (factory or model.prepare)(root, question, on_event)


def public_record(ctx, events=None):
    """仅投影用户所需字段；源码、日志、消息和岗位内部成果只保留在本地。"""
    sources = {}
    for key, source in ctx["evidence"].items():
        item = {field: source[field] for field in ("file", "line", "kind", "snapshot", "count", "complete", "version") if field in source}
        if "file" in item:
            path = PureWindowsPath(item["file"])
            if path.anchor or ".." in path.parts or ":" in item["file"]:
                item = {"kind": "来源位置保留在本地报告"}
        sources[key] = model_messages.sanitize(item)
    history = []
    for step in ctx["history"]:
        item = {key: step[key] for key in ("role", "action", "target", "status", "ms", "evidence_ids") if key in step}
        if "tool" in step:
            item["tool"] = step["tool"] if step["tool"] in tools.TOOLS else "拒绝"
        history.append(item)
    usage = {key: value for key, value in ctx.get("usage", {}).items()
             if key in {"calls", "prompt_tokens", "completion_tokens", "unknown_usage"}}
    failure = ctx.get("failure", {})
    failure = {key: failure[key] for key in ("error_type", "http_status", "error_code",
               "parameter", "response_issue", "agent", "request", "timeout_phase", "timeouts") if key in failure}
    return {"question": project_files.redact(ctx["question"]), "mode": ctx["mode"],
            "answer": project_files.redact(ctx["answer"]), "stop": ctx["stop"],
            "active_agent": ctx["active_agent"], "framework": "OpenAI Swarm",
            "elapsed_ms": ctx.get("elapsed_ms", 0), "usage": usage, "history": history,
            "events": list(events.records) if events is not None else [],
            "failure": failure,
            "checks": model_messages.sanitize(ctx.get("checks", [])),
            "reading": model_messages.sanitize({key: reading.public(row) for key, row in ctx.get("reading", {}).items()}),
            "evidence": sources, "gaps": model_messages.sanitize(ctx.get("gaps", [])),
            "conflicts": model_messages.sanitize(ctx.get("conflicts", []))}


def save_result(root, ctx, events=None):
    """完整报告留在工具目录；浏览器下载的是经过投影的用户报告。"""
    local = ctx.copy()
    local.pop("root", None)
    if events is not None:
        local["events"] = list(events.records)
    path = jobs.save(root, "agents", local)
    with path.with_suffix(".md").open("x", encoding="utf-8-sig") as stream:
        stream.write(report.markdown(report.render(ctx)))
    public = public_record(ctx, events)
    text = report.render(public)
    if ctx.get("code") or ctx.get("runs"):
        text += "\n" + "\n".join(report.order_sections(ctx))
    text += "\n\n## 操作轨迹\n"
    for step in public["events"] or public["history"]:
        text += "\n- " + step["role"] + " · " + (step.get("tool") or step.get("action", ""))
        if step.get("target"):
            text += " → " + step["target"]
        if step.get("summary"):
            text += " · " + step["summary"]
    return {"record": public, "markdown": report.markdown(project_files.redact(text)), "name": path.stem}


def execute_investigation(root, question, session):
    """成功和中断均保存实际观察；中断结果作为异常属性留给 HTTP 层。"""
    started, ctx = time.perf_counter(), None
    try:
        ctx = session.run(root, question)
        ctx["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 2)
        return save_result(root, ctx, getattr(session, "events", None))
    except Exception as error:
        partial = getattr(error, "context", ctx)
        if partial is not None:
            partial["stop"] = "调查中断，已保留已完成步骤"
            partial["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 2)
            if isinstance(error, model.ModelRequestError):
                partial["failure"] = error.detail
                partial["gaps"].append(str(error))
            partial["answer"] = report.complete_answer(partial, partial.get("answer", ""))
            try:
                error.partial = save_result(root, partial, getattr(session, "events", None))
            except Exception:
                pass
        raise


def investigate(root, payload, allow_model, on_event=None, factory=None):
    """保留旧 /ask 的返回形状，与实时入口共用执行及保存。"""
    session, question = prepare_investigation(root, payload, allow_model, on_event, factory, legacy=True)
    try:
        return execute_investigation(root, question, session)
    finally:
        session.close()


def public_error(error, validation=False):
    if isinstance(error, model.ModelRequestError):
        return str(error)
    if validation and isinstance(error, ValueError):
        return project_files.redact(str(error))[:400]
    return "调查中断，请检查模型连接或输出目录权限；已收到的步骤仍保留"


class Handler(BaseHTTPRequestHandler):
    """每条流独占当前连接，写一行就 flush，断开后不再发起模型请求。"""
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        self.connection.settimeout(15)
        self.streaming = False

    def send_headers(self, status, mime, length=None):
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.close_connection = True

    def reply(self, value, status=200, mime="application/json"):
        body = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_headers(status, mime, len(body))
        self.wfile.write(body)
        self.wfile.flush()

    def write_event(self, event):
        try:
            ready, _, _ = select.select([self.connection], [], [], 0)
            if ready and not self.connection.recv(1, socket.MSG_PEEK):
                raise ClientDisconnected("客户端已断开")
            self.wfile.write((json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8"))
            self.wfile.flush()
        except (OSError, ValueError) as error:
            raise ClientDisconnected("客户端已断开") from error

    def ask_stream(self, root, payload):
        events = event_sink(self.write_event)
        session, question = prepare_investigation(root, payload, self.server.allow_model,
                                                  events, self.server.model_factory)
        try:
            self.streaming = True
            self.send_headers(200, "application/x-ndjson")
            try:
                result = execute_investigation(root, question, session)
            except ClientDisconnected:
                return
            except Exception as error:
                partial = getattr(error, "partial", None)
                role = partial["record"]["active_agent"] if partial else "Manager"
                events.emit(role, "error", "failed", summary="调查中断，已完成步骤保留",
                            ms=partial["record"]["elapsed_ms"] if partial else 0,
                            error=public_error(error), result=partial)
            else:
                events.emit("Manager", "result", "completed", ms=result["record"]["elapsed_ms"],
                            summary=result["record"]["stop"], result=result)
        finally:
            session.close()

    def do_GET(self):
        pages = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
                 "/stream.js": ("stream.js", "text/javascript"), "/style.css": ("style.css", "text/css")}
        if self.path not in pages or self.headers.get("Host") != self.server.host:
            return self.reply({}, 404)
        name, mime = pages[self.path]
        self.reply((Path(__file__).parent / "web" / name).read_bytes(), mime=mime)

    def do_POST(self):
        if self.headers.get("Host") != self.server.host or self.headers.get("Origin") != "http://" + self.server.host:
            return self.reply({}, 403)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if (not 0 < length <= 8192 or self.headers.get_content_type() != "application/json"
                    or self.headers.get("Transfer-Encoding")):
                return self.reply({}, 400)
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                return self.reply({}, 400)
            if self.path == "/status":
                result = project_status(self.server)
            elif self.path == "/project":
                result = switch_project(self.server, data)
            elif self.path == "/overview":
                with project_access(self.server, data.get("project_version")) as root:
                    result = model_messages.sanitize(overview(root))
            elif self.path == "/ask/stream":
                with project_access(self.server, data.get("project_version")) as root:
                    return self.ask_stream(root, data)
            elif self.path == "/ask":
                with project_access(self.server, data.get("project_version")) as root:
                    result = investigate(root, data, self.server.allow_model, factory=self.server.model_factory)
            else:
                return self.reply({}, 404)
            self.reply(result)
        except (ClientDisconnected, BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception as error:
            if self.streaming:
                # 流式响应头已经发送，绝不再发送第二组 HTTP 响应头。
                self.close_connection = True
                return
            status = 409 if isinstance(error, ProjectBusyError) else 400 if isinstance(error, (ValueError, RuntimeError)) else 500
            body = {"error": public_error(error, validation=isinstance(error, ValueError))}
            if getattr(error, "partial", None):
                body["result"] = error.partial
            self.reply(body, status)


def server(root=None, port=8765, online=False, model_factory=None, read_timeout=45):
    """只监听 IPv4 回环；factory 仅供进程内测试注入，HTTP 不接受决策源。"""
    model.request_timeout(read_timeout)
    root = tools.new_context(root)["root"] if root is not None else None
    if model_factory is None:
        def model_factory(root, question, on_event):
            return model.prepare(root, question, on_event, read_timeout=read_timeout)
    app = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    app.host = f"127.0.0.1:{app.server_port}"
    app.root, app.allow_model, app.model_factory = root, online, model_factory
    app.project_lock = threading.Lock()
    app.project_version, app.active_requests = 1, 0
    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, nargs="?", help="可选项目目录；省略后在网页选择")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--allow-model", action="store_true")
    parser.add_argument("--model-read-timeout", type=int, default=45,
                        help="模型 HTTP 读取等待上限，1 到 300 秒，默认 45；超时不自动重试")
    args = parser.parse_args()
    try:
        with server(args.root, args.port, args.allow_model, read_timeout=args.model_read_timeout) as app:
            print("打开 http://" + app.host + "  ·  Ctrl+C 退出", flush=True)
            app.serve_forever()
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError) as error:
        parser.error(str(error))
