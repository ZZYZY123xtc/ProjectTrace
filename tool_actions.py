"""只读业务工具。每个函数返回结果和可登记的证据位置。"""
from contextlib import closing
import re

import impact
import jobs
import lineage
import memory
import scripts
import project_files


def compare_versions(root, args):
    """只查询 SQLite 最近两份快照，返回差异和快照编号。"""
    with closing(memory.connect(root, False)) as db:
        history = memory.snapshots(db, root)
        changes = memory.compare_latest(db, root)
    if changes is None:
        raise ValueError("已入库快照不足两份")
    sources = []
    for row in history[-2:]:
        sources.append({"database": "projecttrace.db", "snapshot": row[0], "time": row[1]})
    return changes, sources


def inspect_script(root, args):
    """提取脚本结构和行号，省略字符串常量及完整命令参数。"""
    name = args["script"]
    text = "\n".join(project_files.text_lines(root, name))
    suffix = project_files.safe_path(root, name).suffix.lower()
    if suffix == ".py":
        parsed = scripts.parse_python(text)
    elif suffix in (".sh", ".sbatch", ".slurm"):
        parsed = scripts.parse_shell(text)
    else:
        raise ValueError("静态工具只支持 Python 或 Shell，其他文本请使用 read_file")
    items = []
    sources = []
    for group in ("assignments", "files", "commands", "directives"):
        for row in parsed.get(group, []):
            item = {"type": group, "line": row["line"]}
            for key in ("name", "role", "argv", "path", "script"):
                if key in row:
                    item[key] = row[key]
            items.append(item)
            sources.append({"file": name, "line": row["line"]})
    return {"items": items, "issues": parsed.get("issues", [])}, sources


def compact_sources(evidence):
    """从业务证据中只保留路径和行号，不携带原始日志。"""
    sources = []
    for row in evidence:
        sources.append({"file": row["file"], "line": row["line"]})
    return sources


def inspect_job(root, args):
    """按任务号返回状态、版本核验和异常类型，保留原始证据位置。"""
    for job in jobs.list_jobs(root):
        if job["id"] != args["job_id"]:
            continue
        result = {}
        for key in ("id", "run_status", "version_status", "output_status", "files", "issues"):
            result[key] = job[key]
        result["errors"] = []
        for ev in job["evidence"]:
            match = re.fullmatch(r"total=(\d+) kept=(\d+) threshold=(\d+)", ev.get("text", ""))
            if match:
                result["counts"] = match.groups()
        for error in job["errors"]:
            result["errors"].append(error.split(":")[0])
            symbol = re.fullmatch(r"(?:NameError: name|KeyError:) '(\w+)'(?: is not defined)?", error)
            if symbol:
                result["symbol"] = symbol[1]
        return result, compact_sources(job["evidence"])
    raise ValueError("没有找到该任务")


def graph_sources(graph, tasks, reports):
    """从相关任务和报告引用中提取证据位置。"""
    sources = []
    for task in sorted(tasks):
        sources.extend(compact_sources(graph["nodes"][task]["evidence"]))
    for name, line in reports:
        sources.append({"file": name, "line": line})
    return sources


def trace_report(root, args):
    """查找报告中的显式引用，列出所有候选任务和来源核验状态。"""
    graph = lineage.build_graph(root)
    rows = []
    tasks = set()
    refs = []
    for edge in graph["edges"]:
        if edge["relation"] == "引用" and edge["to"] == "report:" + args["report"]:
            rows.append(edge)
            tasks.update(edge["candidates"])
            refs.append((args["report"], edge["line"]))
    if not rows:
        raise ValueError("未找到可解析的报告引用")
    return rows, graph_sources(graph, tasks, refs)


def analyze_impact(root, args):
    """沿用已有影响分析，附加起点、传播链及报告的证据位置。"""
    graph = lineage.build_graph(root)
    result = impact.analyze(graph, args["script"], args.get("preview", False))
    tasks = set()
    refs = []
    for edge in graph["edges"]:
        if edge["relation"] == "脚本" and edge["from"] in result["versions"]:
            tasks.add(edge["to"])
    for item in result["outputs"] + result["reports"]:
        for node in item["chain"]:
            if node.startswith("job:"):
                tasks.add(node)
    for item in result["reports"]:
        name = graph["nodes"][item["chain"][-1]]["path"]
        refs.append((name, item["line"]))
    return result, graph_sources(graph, tasks, refs)
