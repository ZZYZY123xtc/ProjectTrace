"""Step 08 离线工具调用入口，项目目录由宿主固定。"""
import argparse
import csv
import json
import sqlite3
import time
from pathlib import Path, PureWindowsPath

import jobs
import scanner
import tool_actions as actions
import project_files
import deliveries
import reading


# 每项依次为业务函数、用途、必填参数名；通用工具的可选参数在 OPTIONS。
TOOLS = {
    "search_files": (project_files.search_files, "递归文件清单和精确扩展名计数；kind=code 筛代码，extension=.r 筛R脚本，total_matches 为范围内总数", None),
    "list_directory": (project_files.list_directory, "浏览一层目录，使用 path 和 offset 继续探索", None),
    "read_file": (project_files.read_file, "读取项目内文本片段，带行号，使用 start 继续读取", "path"),
    "search_text": (project_files.search_text, "搜索文本内容，缩小 path 可继续调查", "query"),
    "compare_versions": (actions.compare_versions, "只读比较最近两份数据库快照", None),
    "inspect_script": (actions.inspect_script, "查询脚本结构和源码行号", "script"),
    "inspect_job": (actions.inspect_job, "核对任务状态和三个文件版本", "job_id"),
    "inspect_runs": (actions.inspect_runs, "审计项目内历史、终端记录和日志；无需 Slurm，区分调用记录与成功证据", None),
    "trace_report": (actions.trace_report, "追踪 Markdown 报告引用来源", "report"),
    "analyze_impact": (actions.analyze_impact, "调查脚本变更的下游影响", "script"),
}
ROLES = {
    "Manager": ["search_files", "list_directory"],
    "Code": ["search_files", "list_directory", "read_file", "search_text", "inspect_script", "compare_versions"],
    "Run": ["search_files", "list_directory", "read_file", "search_text", "inspect_job", "inspect_runs"],
    "Trace": ["search_files", "list_directory", "read_file", "search_text", "trace_report", "analyze_impact"],
}


readable = project_files.readable


def authorize_path(context, role, name, args):
    """业务执行前验证路径、隐藏目录、文件类型和派单范围。"""
    if name in {"inspect_job", "compare_versions"} and context.get("task") and context["task"][-1]["scope"] != ".":
        raise ValueError("此汇总工具需要 Manager 明确派单全项目范围")
    for key in ("path", "script", "report"):
        if key not in args:
            continue
        path = project_files.safe_path(context["root"], args[key])
        relative = path.relative_to(context["root"])
        if any(part.startswith(".") for part in relative.parts[:-1]) or (path.name.startswith(".") and path.name.lower() != ".rhistory"):
            raise ValueError("拒绝隐藏目录或敏感文件")
        if role != "Manager" and context.get("task"):
            scope = project_files.safe_path(context["root"], context["task"][-1]["scope"])
            if not path.is_relative_to(scope):
                location = project_files.redact(scope.relative_to(context["root"]).as_posix())
                raise ValueError(f"路径超出当前派单范围 {location}；请在此范围指定 path，或交回 Manager 请求扩大范围")
        if name == "analyze_impact" and not readable("Code", relative):
            raise ValueError("影响分析需要代码或配置路径")
        if name in {"read_file", "inspect_script", "trace_report"}:
            if not readable(role, relative):
                raise ValueError("岗位无权读取该文件类型")
        if name == "inspect_runs" and path.is_file() and not readable("Run", relative):
            raise ValueError("运行审计只接受运行记录文件或目录")


OPTIONS = {
    "inspect_runs": {"path": ("string", ".")},
    "list_directory": {"path": ("string", "."), "offset": ("integer", 0)},
    "search_files": {"path": ("string", "."), "offset": ("integer", 0),
                     "include_excluded": ("boolean", False), "name": ("string", ""),
                     "extension": ("string", ""), "kind": ("string", "all")},
    "read_file": {"start": ("integer", 1), "count": ("integer", 40), "resume": ("boolean", True)},
    "search_text": {"path": ("string", "."), "include_excluded": ("boolean", False)},
}


def new_context(root):
    """解析项目路径，返回一次离线调查共享的上下文。"""
    root = Path(root).resolve(strict=True)
    if not root.is_dir() or scanner.OUTPUT.resolve().is_relative_to(root):
        raise ValueError("需要有效项目目录，且输出必须在扫描范围之外")
    return {"root": root, "evidence": {}, "history": [], "observations": [],
            "task": [], "code": [], "runs": [], "trace": [], "gaps": []}


def schema(name):
    """从工具登记表生成函数定义，供参数检查和未来模型调用共用。"""
    function, description, key = TOOLS[name]
    params = {"type": "object", "properties": {}, "required": [], "additionalProperties": False}
    if key:
        params["properties"][key] = {"type": "string", "minLength": 1}
        params["required"].append(key)
    if name == "analyze_impact":
        params["properties"]["preview"] = {"type": "boolean", "description": "包含未改变版本"}
    for option, (kind, default) in OPTIONS.get(name, {}).items():
        params["properties"][option] = {"type": kind, "default": default}
    return {"type": "function", "function": {"name": name, "description": description,
                                              "parameters": params}}


def available_tools(role):
    """按角色筛选定义，不向调用方暴露 Python 函数对象。"""
    return [schema(name) for name in ROLES.get(role, [])]


def validate(role, name, args):
    """先授权，再检查参数的键、类型和路径；返回规范化参数。"""
    if not isinstance(name, str) or name not in ROLES.get(role, []):
        raise ValueError("角色无权调用该工具或工具不存在")
    params = schema(name)["function"]["parameters"]
    if not isinstance(args, dict) or set(args) - set(params["properties"]):
        raise ValueError("参数必须是字典且不可包含额外字段")
    clean = args.copy()
    for key in params["required"]:
        if key not in args:
            raise ValueError(f"缺少参数 {key}")
    for key, value in args.items():
        kind = params["properties"][key]["type"]
        expected = {"string": str, "boolean": bool, "integer": int}[kind]
        if type(value) is not expected:
            raise ValueError(f"{key} 类型错误")
        if kind == "string" and ((not value.strip() and not (name == "search_files" and key in ("name", "extension"))) or "\0" in value):
            raise ValueError(f"{key} 必须是非空字符串")
        if key in ("script", "report", "path"):
            path = PureWindowsPath(value)
            if path.anchor or ".." in path.parts or ":" in value or (not path.parts and not (key == "path" and value == ".")):
                raise ValueError("只允许项目内相对路径")
            clean[key] = path.as_posix()
        if kind == "integer" and (value < (1 if key in ("start", "count") else 0)):
            raise ValueError(f"{key} 超出范围")
        if key == "count":
            clean[key] = min(value, 80)
        if key == "kind" and value not in ("all", "code"):
            raise ValueError("kind 应为 all 或 code")
        if key == "extension" and value and not value.startswith("."):
            clean[key] = "." + value
    if "preview" in args and type(args["preview"]) is not bool:
        raise ValueError("preview 必须是布尔值")
    return clean


def register(context, sources):
    """将本次工具给出的来源登记为编号，相同来源复用编号。"""
    registry = context["evidence"]
    lookup = {}
    for key, source in registry.items():
        lookup[json.dumps(source, sort_keys=True)] = key
    ids = []
    for source in sources:
        token = json.dumps(source, sort_keys=True)
        if token not in lookup:
            key = f"E{len(registry) + 1:04d}"
            registry[key] = source
            lookup[token] = key
        ids.append(lookup[token])
    return list(dict.fromkeys(ids))


def verify_citations(context, ids):
    """仅校验引用是否登记，不代替对结论和证据内容的复核。"""
    if not isinstance(ids, list) or not ids:
        return False
    for key in ids:
        if not isinstance(key, str) or key not in context["evidence"]:
            return False
    return True


def call_tool(context, role, name, args):
    """校验并调度白名单函数，统一返回业务数据、证据编号和错误。"""
    start = time.perf_counter()
    result = {"ok": False, "data": None, "evidence_ids": [], "error": None}
    summary = {}
    try:
        clean = validate(role, name, args)
        for key, value in clean.items():
            summary[key] = value if type(value) in (int, bool) else f"{len(value)} 字符"
        if name in {"search_text", "search_files", "list_directory", "inspect_runs"}:
            clean.setdefault("path", ".")
        authorize_path(context, role, name, clean)
        tracked = role == "Code" and name in {"read_file", "inspect_script"}
        if tracked:
            file_key, version, clean = reading.plan(context, name, clean)
        function = TOOLS[name][0]
        if name == "search_text":
            data, sources = project_files.search_text(context["root"], clean,
                allowed=lambda path: readable(role, path.relative_to(context["root"])))
        elif name in {"trace_report", "analyze_impact"}:
            data, sources = actions.trace_delivered(context, name, clean)
        else:
            data, sources = function(context["root"], clean)
        if tracked:
            if reading.file_version(project_files.safe_path(context["root"], file_key)) != version:
                raise ValueError("文件在读取期间发生变化，本次结果未采纳，请重新读取")
            sources = [{**source, "version": version} for source in sources]
        result["evidence_ids"] = register(context, sources)
        if tracked:
            if name == "read_file":
                data["requested_start"] = args.get("start", 1)
                data["read_start"] = clean.get("start", 1)
            for output in data.get("outputs", []):
                output["evidence_ids"] = [eid for eid in result["evidence_ids"]
                                           if context["evidence"][eid].get("line") == output["line"]]
            reading.update(context, name, file_key, version, data, result["evidence_ids"])
        result["data"] = data
        result["ok"] = True
    except (ValueError, OSError, RuntimeError, SyntaxError, csv.Error, sqlite3.Error) as error:
        result["error"] = str(error)
    elapsed = round((time.perf_counter() - start) * 1000, 2)
    context["history"].append({"role": role, "tool": name if name in ROLES.get(role, []) else "拒绝",
                               "arguments": summary, "evidence_ids": result["evidence_ids"].copy(),
                               "ms": elapsed, "status": "完成" if result["ok"] else "失败"})
    context.setdefault("observations", []).append({"role": role, "tool": name,
                                                  "arguments": args, "result": result})
    deliveries.capture(context, role, name, result)
    return result


def main():
    """PowerShell 离线入口。省略工具名时仅列出本角色的定义。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("role", choices=ROLES)
    parser.add_argument("tool", nargs="?")
    parser.add_argument("arguments", nargs="*", help="键=值，例如 preview=true")
    args = parser.parse_args()
    if not args.tool:
        print(json.dumps(available_tools(args.role), ensure_ascii=False, indent=2))
        return
    params = {}
    for raw in args.arguments:
        key, sep, value = raw.partition("=")
        if not sep or key in params:
            parser.error("参数请使用不重复的 键=值")
        if key == "preview" and value in ("true", "false"):
            value = value == "true"
        params[key] = value
    try:
        context = new_context(args.root)
        result = call_tool(context, args.role, args.tool, params)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if not result["ok"]:
            parser.exit(1)
        print(jobs.save(context["root"], "tools", {"mode": "离线模拟", "result": result,
                         "history": context["history"], "evidence": context["evidence"]}))
    except (OSError, ValueError, RuntimeError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
