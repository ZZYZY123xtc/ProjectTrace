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
        if role.startswith("output"):
            source, target = task, node
            relation = "输出候选"
            if job["run_status"] == "失败":
                relation = "失败任务输出候选"
            elif job["run_status"] in {"调度成功", "确认成功"} and job["end"] and item["historical"]:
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


def graph_from_records(tasks, references, dependencies=()):
    """纯建图：仅使用已读入的记录，不扫描目录、不解析脚本日志。"""
    graph = {"nodes": {}, "edges": [], "issues": [], "static_dependencies": list(dependencies)}
    for task in tasks:
        add_job(graph, task)
    for dependency in dependencies:
        source = dependency.get("source_script")
        target = dependency.get("path") or dependency.get("script")
        if not source or not target:
            continue
        script_node = "static:script:" + source
        file_node = ("static:script:" if dependency.get("role") == "调用" else "static:path:") + target
        graph["nodes"][script_node] = {"type": "静态脚本", "path": source}
        graph["nodes"][file_node] = {"type": "静态脚本" if dependency.get("role") == "调用" else "静态文件候选", "path": target}
        origin, destination = script_node, file_node
        if dependency.get("role") == "输入":
            origin, destination = file_node, script_node
        graph["edges"].append({"from": origin, "to": destination,
            "relation": "静态依赖候选", "verification": "源码意图，未核验执行",
            "line": dependency.get("line"), "uncertain": dependency.get("uncertain", False),
            "dependency_role": dependency.get("role")})
    for reference in references:
        add_reference(graph, reference["report"], reference["line"], reference["path"])
    return graph


def delivered_records(ctx):
    """只整理各岗已交付数据；与目录读取和脚本解析保持分离。"""
    tasks, dependencies = {}, []
    for delivery in ctx.get("runs", []):
        for result in delivery["records"]:
            data = result["data"]
            records = data.get("records", []) + ([data["record"]] if "record" in data else [])
            for record in records:
                tasks[record["id"]] = record
    for delivery in ctx.get("code", []):
        for result in delivery["records"]:
            data = result["data"]
            dependencies.extend({"source_script": data.get("script"), **item}
                                for item in data.get("items", []))
    return list(tasks.values()), dependencies


def design_relations(dependencies):
    """返回调用和数据依赖的部分关系，不按名称或时间制造全局顺序。"""
    relations, outputs = [], {}
    for item in dependencies:
        if item.get("role") == "输出" and item.get("path") and item.get("source_script"):
            outputs.setdefault(item["path"], []).append(item)
    for item in dependencies:
        script = item.get("source_script")
        target = item.get("path") or item.get("script")
        if not script or not target:
            continue
        if item.get("role") == "调用":
            relations.append({"from": script, "to": target, "relation": "调用候选",
                              "line": item["line"], "uncertain": item.get("uncertain", False)})
        elif item.get("role") == "输入":
            for writer in outputs.get(target, []):
                if writer["source_script"] == script:
                    continue
                relations.append({"from": writer["source_script"], "to": script,
                                  "via": target, "relation": "数据依赖候选",
                                  "line": item["line"], "writer_line": writer["line"],
                                  "uncertain": bool(item.get("uncertain") or writer.get("uncertain"))})
    return relations


def read_records(root):
    """独立 CLI 的读入入口，Agent Trace 不调用此函数。"""
    root = Path(root).resolve(strict=True)
    references = []
    for row in scanner.collect(root):
        if row["扩展名"].lower() != ".md":
            continue
        from project_files import safe_path, text_lines
        name = row["相对路径"]
        safe_path(root, name)
        for line, target in links(name, "\n".join(text_lines(root, name))):
            references.append({"report": name, "line": line, "path": target})
    return jobs.list_jobs(root), references


def build_graph(root):
    """保留独立 CLI 的兼容入口。"""
    tasks, references = read_records(root)
    return graph_from_records(tasks, references)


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
