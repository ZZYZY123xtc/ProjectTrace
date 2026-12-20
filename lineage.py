"""Step 06 从任务证据和 Markdown 相对链接建立有向图。"""
import argparse
import csv
import posixpath
import re
from pathlib import Path

import jobs
import scanner
import scripts
from job_logs import read_text


def add_job(graph, job):
    """按路径和历史摘要区分文件版本；无摘要时只保留该任务的候选节点。"""
    task = "job:" + job["id"]
    graph["nodes"][task] = {"type": "任务", "status": job["run_status"],
                            "evidence": job["evidence"], "issues": job["issues"]}
    for role, item in job["files"].items():
        if not item["path"]:
            continue
        version = item["historical"] or task + ":" + role
        node = "file:" + item["path"] + "#" + version
        graph["nodes"][node] = {"type": "文件", **item}
        source, target = node, task
        relation = "脚本" if role == "script" else "输入"
        if role == "output":
            source, target = task, node
            relation = "输出候选"
            if job["run_status"] == "失败":
                relation = "失败任务输出候选"
            elif job["run_status"] == "调度成功" and job["end"] and item["historical"]:
                relation = "历史输出"
        graph["edges"].append({"from": source, "to": target, "relation": relation,
                               "verification": item["status"]})


def links(name, text):
    """只提取普通 Markdown 本地相对链接，返回行号和规范化项目路径。"""
    for number, line in enumerate(text.splitlines(), 1):
        for raw in re.findall(r"(?<!!)\[[^\]]*\]\(([^)]+)\)", line):
            if raw.startswith(("/", "#")) or ":" in raw:
                continue
            path = posixpath.join(posixpath.dirname(name), raw.split("#")[0])
            target = scripts.candidate(path)
            if target:
                yield number, target


def add_reference(graph, name, line, path):
    """按路径保留所有写入候选，只有唯一写入且当前摘要匹配才关联到任务。"""
    report = "report:" + name
    graph["nodes"][report] = {"type": "报告", "path": name}
    writers = []
    for edge in graph["edges"]:
        node = graph["nodes"][edge["to"]]
        if node["type"] == "文件" and node["path"] == path:
            writers.append(edge)
    source = "path:" + path
    status = "来源未核验"
    if len(writers) > 1:
        status = "多次写入，来源不唯一"
    elif writers:
        edge = writers[0]
        if edge["relation"] == "历史输出" and edge["verification"] == "一致":
            source = edge["to"]
            status = "输出摘要一致"
    if source.startswith("path:"):
        graph["nodes"][source] = {"type": "引用路径", "path": path}
    graph["edges"].append({"from": source, "to": report, "relation": "引用",
                           "line": line, "verification": status,
                           "candidates": [edge["from"] for edge in writers]})


def build_graph(root):
    """先构造任务边，再关联报告引用，返回节点、边和解析缺口。"""
    root = Path(root).resolve(strict=True)
    graph = {"nodes": {}, "edges": [], "issues": []}
    for job in jobs.list_jobs(root):
        add_job(graph, job)
    for row in scanner.collect(root):
        if row["扩展名"].lower() != ".md":
            continue
        path = Path(row["绝对路径"])
        try:
            if path.resolve(strict=True) != path or not path.is_relative_to(root):
                raise ValueError("报告路径改变")
            name = row["相对路径"]
            for line, target in links(name, read_text(path)):
                add_reference(graph, name, line, target)
        except (OSError, ValueError) as error:
            graph["issues"].append(f"{path} {error}")
    return graph


def main():
    """读取目录，打印各条有向边，导出可复用的 JSON 图。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    root = parser.parse_args().root.resolve()
    try:
        graph = build_graph(root)
        for edge in graph["edges"]:
            print(edge["from"].split("#")[0], "->", edge["to"].split("#")[0],
                  edge["relation"], edge["verification"], edge.get("line", ""))
        for issue in graph["issues"]:
            print(issue)
        print(jobs.save(root, "lineage", graph))
    except (OSError, ValueError, csv.Error) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
