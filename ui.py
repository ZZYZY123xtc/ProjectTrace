"""Step 11 本地工作台。启动时固定调查目录，不提供任意文件读取接口。"""
import argparse
import json
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import agent_loop
import jobs
import lineage
import model
import report
import tools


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


def investigate(root, payload, allow_model):
    """仅接受问题和模式，调用现有 Swarm，落盘后返回报告与轨迹。"""
    question = payload.get("question")
    mode = payload.get("mode")
    if not isinstance(question, str) or not 0 < len(question.strip()) <= 500:
        raise ValueError("请输入 1 到 500 字的问题")
    if re.search(r"(?i)sk-|bearer\s|password|api[_-]?key|token\s*[:=]", question):
        raise ValueError("请移除疑似密钥或凭据")
    started = time.perf_counter()
    if mode == "offline":
        ctx = agent_loop.run(root, question)
        ctx["usage"] = {"calls": 0}
    elif mode == "model" and allow_model:
        ctx = model.run(root, question)
    else:
        raise ValueError("该模式未启用")
    ctx["elapsed_ms"] = round((time.perf_counter() - started) * 1000)
    ctx.pop("root")
    path = jobs.save(root, "agents", ctx)
    text = report.markdown(report.render(ctx))
    with path.with_suffix(".md").open("x", encoding="utf-8-sig") as stream:
        stream.write(text)
    return {"record": ctx, "markdown": text, "name": path.stem}


class Handler(BaseHTTPRequestHandler):
    """只提供固定页面和本地同源请求。"""

    def reply(self, value, status=200, mime="application/json"):
        body = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        pages = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
                 "/style.css": ("style.css", "text/css")}
        if self.path not in pages or self.headers.get("Host") != self.server.host:
            return self.reply({}, 404)
        name, mime = pages[self.path]
        self.reply((Path(__file__).parent / "web" / name).read_bytes(), mime=mime)

    def do_POST(self):
        if self.headers.get("Host") != self.server.host or self.headers.get("Origin") != "http://" + self.server.host:
            return self.reply({}, 403)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 8192 or self.headers.get_content_type() != "application/json":
                return self.reply({}, 400)
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                return self.reply({}, 400)
            if self.path == "/overview":
                result = overview(self.server.root)
                result["model"] = self.server.allow_model
            elif self.path == "/ask":
                result = investigate(self.server.root, data, self.server.allow_model)
            else:
                return self.reply({}, 404)
            self.reply(result)
        except (ValueError, RuntimeError) as error:
            self.reply({"error": str(error)}, 400)
        except Exception:
            self.reply({"error": "调查失败，请检查项目格式与输出目录权限"}, 500)


def server(root, port=8765, online=False):
    """只监听 IPv4 回环地址，联网模式必须由启动者显式打开。"""
    root = tools.new_context(root)["root"]
    if online:
        model.configured().swarm.client.close()
    app = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    app.host = f"127.0.0.1:{app.server_port}"
    app.root = root
    app.allow_model = online
    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--allow-model", action="store_true")
    args = parser.parse_args()
    try:
        with server(args.root, args.port, args.allow_model) as app:
            print("打开 http://" + app.host + "  ·  Ctrl+C 退出", flush=True)
            app.serve_forever()
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError) as error:
        parser.error(str(error))
