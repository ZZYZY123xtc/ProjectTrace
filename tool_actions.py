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
    lines = project_files.text_lines(root, name)
    text = "\n".join(lines)
    suffix = project_files.safe_path(root, name).suffix.lower()
    if suffix == ".py":
        parsed = scripts.parse_python(text)
    elif suffix == ".r":
        parsed = scripts.inspect_r(text)
    elif suffix in (".sh", ".bash", ".sbatch", ".slurm"):
        parsed = scripts.parse_shell(text)
    else:
        raise ValueError("静态工具支持 R、Python 或 Shell，其他文本请使用 read_file")
    items = []
    sources = []
    for group in ("assignments", "files", "commands", "directives"):
        for row in parsed.get(group, []):
            item = {"type": group, "line": row["line"]}
            for key in ("name", "role", "argv", "path", "script", "function",
                        "expression", "uncertain", "issues"):
                if key in row:
                    item[key] = row[key]
            items.append(item)
            sources.append({"file": name, "line": row["line"]})
    outputs = [item.copy() for item in items if item.get("role") == "输出"]
    complete = parsed.get("complete", True) and not any("未闭合" in issue for issue in parsed.get("issues", []))
    return {"script": name, "items": items, "outputs": outputs,
            "coverage": {"mode": "whole_file", "total_lines": len(lines), "complete": complete,
                         "note": "本地扫描整份脚本，仅提取受支持的静态调用；不执行脚本"},
            "backend": parsed.get("backend", "python"),
            "backend_note": parsed.get("backend_note", "Python 静态扫描"),
            "issues": parsed.get("issues", []),
            "assumptions": parsed.get("assumptions", ["静态候选，工作目录暂按项目根解释"])}, sources


def compact_sources(evidence):
    """从业务证据中只保留路径和行号，不携带原始日志。"""
    sources = []
    for row in evidence:
        sources.append({"file": row["file"], "line": row["line"]})
    return sources


def inspect_runs(root, args):
    """返回非 Slurm 执行台账及证据位置；不执行命令，不读取源码正文。"""
    result = jobs.list_runs(root, args.get("path", "."))
    sources = [source for record in result["records"] for source in record["evidence"]]
    return result, sources


def job_facts(job):
    """生成带精确任务号和来源类型的有限事实，不把摘要一致当作成功。"""
    if job["run_status"] not in {"失败", "调度成功"}:
        return []
    status_sources = compact_sources([row for row in job["evidence"]
        if row["file"] == jobs.ACCOUNT or row.get("text") in job["errors"]])
    if not status_sources:
        return []
    def fact(kind, answer, sources):
        return {"kind": kind, "target": job["id"], "answer": answer, "sources": sources}
    facts = [fact("job_status", "任务记录状态：" + job["run_status"], status_sources)]
    if job["run_status"] == "失败":
        facts.append(fact("output_success", "不能：任务记录显示失败；即使有残留文件或摘要一致，也不能证明运行成功。"
                          "文件内容完整性未核验。", status_sources))
        errors = [row for row in job["evidence"] if row.get("text") in job["errors"]]
        if errors:
            facts.append(fact("job_error", "运行记录的直接错误：" + "；".join(job["errors"]) +
                              "。更上游的成因未核验。", status_sources + compact_sources(errors)))
    return facts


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
        result["record"] = {key: job[key] for key in ("id", "run_status", "end", "files", "issues", "errors")}
        result["record"]["evidence"] = compact_sources(job["evidence"])
        result["record"]["command"] = {role: item["path"] for role, item in job["files"].items()}
        result["record"]["times"] = [{key: row[key] for key in ("Start", "End", "Submit") if key in row}
                                    for row in job["account"]]
        result["facts"] = job_facts(job)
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


def trace_delivered(ctx, name, args):
    """Trace 只读报告和交付记录，缺材料不重新调查其他岗位。"""
    tasks, dependencies = lineage.delivered_records(ctx)
    references, sources = [], []
    reports = [args["report"]] if "report" in args else []
    if name == "analyze_impact":
        for observation in ctx["observations"]:
            if observation["role"] == "Trace" and observation["tool"] == "trace_report" and observation["result"]["ok"]:
                reports.append(observation["arguments"]["report"])
    for report_name in dict.fromkeys(reports):
        # 再次验证已解析的报告路径，绝不沿引用读取目标文件。
        import tools
        tools.authorize_path(ctx, "Trace", "trace_report", {"report": report_name})
        for line, path in lineage.links(report_name, "\n".join(project_files.text_lines(ctx["root"], report_name))):
            references.append({"report": report_name, "line": line, "path": path})
            sources.append({"file": report_name, "line": line})
    graph = lineage.graph_from_records(tasks, references, dependencies)
    if not ctx["code"]:
        graph["issues"].append("缺少 Code 代码流程交付，请 Manager 补查")
    if not tasks:
        graph["issues"].append("缺少 Run 结构化执行台账，请 Manager 补查")
    if name == "analyze_impact":
        result = impact.analyze(graph, args["script"], args.get("preview", False))
        result["static_dependencies"] = dependencies
    else:
        result = {"references": [edge for edge in graph["edges"] if edge["relation"] == "引用"],
                  "issues": graph["issues"], "static_dependencies": dependencies}
    result["design_relations"] = lineage.design_relations(dependencies)
    return result, sources
