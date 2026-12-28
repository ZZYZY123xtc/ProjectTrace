"""Step 07 对比脚本运行时摘要，沿已核验的历史关系列出复核范围。"""
import argparse
import csv
from collections import deque
from pathlib import Path

import jobs
import lineage
import scripts


def index_graph(graph):
    """按来源建立邻接表，同时统计同一路径上的所有候选写入者。"""
    outgoing = {}
    writers = {}
    for edge in graph["edges"]:
        outgoing.setdefault(edge["from"], []).append(edge)
        target = graph["nodes"][edge["to"]]
        if target["type"] == "文件" and "输出" in edge["relation"]:
            writers.setdefault(target["path"], set()).add(edge["from"])
    return outgoing, writers


def check_edge(edge, nodes, writers):
    """返回停止沿此边传播的原因；空字符串表示可以继续。"""
    relation = edge["relation"]
    target = nodes[edge["to"]]
    if relation == "引用":
        if edge["verification"] != "输出摘要一致":
            return "报告来源未确认"
    elif relation in ("脚本", "输入"):
        if target["status"] not in {"调度成功", "确认成功"}:
            return target["status"]
    elif relation != "历史输出":
        return relation
    elif len(writers[target["path"]]) > 1:
        return "多次写入，来源不唯一"
    elif edge["verification"] != "一致":
        return "当前产物未通过核验：" + edge["verification"]
    return ""


def trace(graph, starts, outgoing, writers, result):
    """队列按任务层级推进；每个节点展开一次，引用按报告行去重。"""
    queue = deque()
    for start in starts:
        queue.append((start, [start], 0))
    visited = set()
    references = set()
    while queue:
        node, chain, depth = queue.popleft()
        if node in visited:
            continue
        visited.add(node)
        for edge in outgoing.get(node, []):
            target = edge["to"]
            reason = check_edge(edge, graph["nodes"], writers)
            if reason:
                result["stopped"].append({"edge": edge, "reason": reason})
                continue
            path = chain + [target]
            if edge["relation"] == "引用":
                key = (target, edge["line"], node)
                if key not in references:
                    references.add(key)
                    result["reports"].append({"chain": path, "line": edge["line"]})
                continue
            if target not in visited:
                step = depth
                if edge["relation"] == "历史输出":
                    step += 1
                queue.append((target, path, step))
        if depth and graph["nodes"][node]["type"] == "文件":
            result["outputs"].append({"chain": chain, "level": depth})


def analyze(graph, script, preview=False):
    """按历史版本选择变化起点；预览模式也包括摘要相同的已核验版本。"""
    outgoing, writers = index_graph(graph)
    result = {"script": script, "preview": preview, "versions": {}, "outputs": [],
              "reports": [], "stopped": [], "issues": list(graph["issues"])}
    starts = []
    for edge in graph["edges"]:
        node = graph["nodes"][edge["from"]]
        if edge["relation"] != "脚本" or node["path"] != script:
            continue
        status = edge["verification"]
        result["versions"][edge["from"]] = node
        if status == "已变化" or (preview and status == "一致"):
            starts.append(edge["from"])
        elif status != "一致":
            result["issues"].append(edge["to"] + " 脚本未核验：" + status)
    if not result["versions"]:
        result["issues"].append("没有匹配的历史脚本记录")
    trace(graph, starts, outgoing, writers, result)
    flag_gaps(graph, result)
    confirmed = {graph["nodes"][item["chain"][-1]]["path"]
                 for item in result["outputs"] + result["reports"]}
    result["candidates"] = [item for item in candidate_impacts(graph, script)
                            if item["path"] not in confirmed and not item["path"].startswith("job:")]
    result["unknown"] = list(dict.fromkeys(result["issues"] + [item["reason"] for item in result["stopped"]]))
    if any(item.get("path") is None and item.get("source_script") == script
           for item in graph.get("static_dependencies", []) if item.get("type") == "files"):
        result["unknown"].append("起点有动态文件路径，无法列全下游")
    return result


def candidate_impacts(graph, script):
    """按路径传播静态或未核验的影响候选，绝不合并进已核实的版本链。"""
    adjacency, nodes = {}, graph["nodes"]
    for edge in graph["edges"]:
        if edge["relation"] == "静态依赖候选":
            source, target = nodes[edge["from"]]["path"], nodes[edge["to"]]["path"]
            if edge.get("dependency_role") == "调用":
                # 修改被调用脚本，需要复核调用方，方向与调用箭头相反。
                source, target = target, source
        elif edge["relation"] == "脚本":
            source, target = nodes[edge["from"]]["path"], edge["to"]
        elif edge["relation"] == "输入":
            source, target = nodes[edge["from"]]["path"], edge["to"]
        elif "输出" in edge["relation"]:
            source, target = edge["from"], nodes[edge["to"]]["path"]
        elif edge["relation"] == "引用":
            source, target = nodes[edge["from"]]["path"], nodes[edge["to"]]["path"]
        else:
            continue
        adjacency.setdefault(source, []).append((target, edge))
    queue, visited, candidates = deque([(script, [script])]), set(), []
    while queue:
        source, chain = queue.popleft()
        if source in visited:
            continue
        visited.add(source)
        for target, edge in adjacency.get(source, []):
            if target in chain:
                continue
            next_chain = chain + [target]
            candidates.append({"path": target, "chain": next_chain, "line": edge.get("line"),
                               "reason": "仅路径或静态关系候选，不证明已执行或采用",
                               "verification": edge["verification"]})
            queue.append((target, next_chain))
    return candidates


def flag_gaps(graph, result):
    """同路径的下游输入缺少历史摘要时，只提示可能关联，不合并节点。"""
    paths = set()
    for output in result["outputs"]:
        paths.add(graph["nodes"][output["chain"][-1]]["path"])
    for edge in graph["edges"]:
        if edge["relation"] == "输入":
            node = graph["nodes"][edge["from"]]
            if node["path"] in paths and not node.get("historical"):
                result["issues"].append(edge["to"] + " 输入版本未知 " + node["path"])


def show(result):
    """打印版本、分层复核顺序和无法确定的关系。"""
    print("依赖预览（含未变化版本）" if result["preview"] else "实际变更复核范围")
    for item in result["versions"].values():
        print(item["path"], item["status"], "历史摘要", item["historical"])
    print("结果数", len(result["outputs"]), "报告引用数", len(result["reports"]))
    for item in result["outputs"]:
        label = "优先复核" if item["level"] == 1 else "间接依赖"
        print(label, "第", item["level"], "级", item["chain"][-2], item["chain"][-1].split("#")[0])
    for item in result["reports"]:
        print(item["chain"][-1], "第", item["line"], "行")
    for item in result["stopped"]:
        print("停止追踪", item["edge"]["to"], item["reason"])
    for issue in result["issues"]:
        print("证据缺口", issue)


def main():
    """读取项目和脚本相对路径，保存含完整图与证据链的 JSON。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--script", required=True, help="脚本相对路径")
    parser.add_argument("--preview", action="store_true", help="包括未变化的版本，预览依赖")
    args = parser.parse_args()
    root = args.root.resolve()
    script = scripts.candidate(Path(args.script).as_posix())
    if not script or not root.is_dir():
        parser.error("请提供项目目录和项目内脚本相对路径")
    try:
        graph = lineage.build_graph(root)
        result = analyze(graph, script, args.preview)
        show(result)
        result["graph"] = graph
        print(jobs.save(root, "impact", result))
    except (OSError, ValueError, csv.Error) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
