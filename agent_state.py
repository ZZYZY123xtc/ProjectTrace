"""与问法无关的调查状态和最终引用检查。"""
import re
from pathlib import PureWindowsPath
import tools


def start(root, question, mode, steps):
    """初始化共享证据、追加式观察和预算，无离线问题分类。"""
    ctx = tools.new_context(root)
    ctx.update({"question": question, "active_agent": "Manager", "observations": [],
                "conflicts": [], "gaps": [], "decisions_left": steps,
                "task": [], "code": [], "runs": [], "trace": [],
                "assignment_start": 0, "handoffs_left": 8, "returns_left": 1, "mode": mode,
                "assignment_steps_left": 4, "reserve_summary": steps >= 4, "closing": False,
                "summarizing": False, "summary_attempted": False, "no_progress_rounds": 0,
                "last_progress": None, "findings": [],
                "reading": {},
                "budget_limited": False,
                "checks": [],
                "decision_limit": steps,
                "answer": "", "stop": "决策次数已达上限"})
    return ctx


def check_items_schema():
    """只允许声明待核验的问题，模型不能提交核验状态、答案或证据。"""
    return {"type": "object", "properties": {
        "question": {"type": "string"},
        "kind": {"type": "string", "enum": ["job_status", "job_error", "output_success", "static_analysis", "other"]},
        "target": {"type": "string"}},
        "required": ["question", "kind", "target"], "additionalProperties": False}


def validate_checks(ctx, args):
    if ctx["active_agent"] != "Manager" or ctx.get("checks"):
        return "仅 Manager 可在调查中登记一次问题清单，不可删除未完成问题"
    if set(args) != {"checks"} or type(args["checks"]) is not list or not 1 <= len(args["checks"]) <= 8:
        return "checks 必须包含 1 到 8 个问题"
    for item in args["checks"]:
        if type(item) is not dict or set(item) != {"question", "kind", "target"}:
            return "每项只接受 question、kind、target，不接受答案、状态或证据"
        if any(type(value) is not str or len(value) > 500 for value in item.values()) or not item["question"].strip():
            return "问题与目标必须是有限文本"
        if item["kind"] not in check_items_schema()["properties"]["kind"]["enum"]:
            return "未知核验类型"
        if item["kind"] == "static_analysis":
            try:
                path = tools.project_files.safe_path(ctx["root"], item["target"])
                if not path.is_file() or not tools.project_files.readable("Code", path.relative_to(ctx["root"])):
                    return "静态分析 target 必须是项目内可读代码文件"
            except (ValueError, OSError):
                return "静态分析 target 必须是项目内可读代码文件"
        elif item["kind"] != "other" and not re.fullmatch(r"\d{1,20}(?:_\d{1,20})?", item["target"]):
            return "任务核验必须给出精确任务号"
    return ""


def refresh_checks(ctx):
    """只用 Run 实际 inspect_job 结果中的后端事实核验，清单不接收模型结论。"""
    for item in ctx.get("checks", []):
        item.update(status="未核验", answer="", evidence_ids=[])
        if item["kind"] == "static_analysis":
            target = PureWindowsPath(item["target"]).as_posix()
            progress = ctx.get("reading", {}).get(target, {})
            for delivery in reversed(ctx["code"]):
                coverage = next((row for row in delivery.get("coverage", []) if row["path"] == target), None)
                if coverage is None:
                    continue
                if delivery.get("status") != "submitted" or not coverage["complete"] or not progress.get("complete") or coverage["version"] != progress.get("version"):
                    break
                findings = [row for row in delivery.get("findings", []) if row.get("origin") == "model"
                            and row["kind"] == "static_candidate" and not row.get("stale")]
                ids = [key for row in findings for key in row["evidence_ids"]
                       if ctx["evidence"].get(key, {}).get("file") == target
                       and "line" in ctx["evidence"][key]
                       and ctx["evidence"][key].get("version") == progress["version"]]
                if ids:
                    item.update(status="已分析", answer="完整覆盖当前版本并收到带来源的静态分析；模型解释未独立核实，实际运行未核验",
                                evidence_ids=list(dict.fromkeys(ids)))
                break
            continue
        for observation in reversed(ctx["observations"]):
            result = observation["result"]
            if observation["role"] != "Run" or observation["tool"] != "inspect_job" or not result["ok"]:
                continue
            data = result["data"]
            if observation["arguments"].get("job_id") != item["target"] or data.get("id") != item["target"]:
                continue
            for fact in data.get("facts", []):
                if fact["kind"] != item["kind"] or fact["target"] != item["target"]:
                    continue
                ids = [key for key in result["evidence_ids"] if key in ctx["evidence"]
                       and ctx["evidence"][key] in fact["sources"]]
                matched = [ctx["evidence"][key] for key in ids]
                if fact["sources"] and all(source in matched for source in fact["sources"]):
                    item.update(status="已核实", answer=fact["answer"], evidence_ids=ids)
            # 同一任务以最近一次成功读取为准，冲突或缺证不能沿用旧的已核实状态。
            break


def checks_complete(ctx):
    """分析交付和后端事实核实分别命名，不把静态分析升级为运行事实。"""
    return bool(ctx.get("checks")) and all(row["status"] in {"已核实", "已分析"} for row in ctx["checks"])


def refresh_recovery(ctx):
    """仅解除已被补查覆盖的自动交回缺口，历史交付和事件仍保留。"""
    analysed = {PureWindowsPath(row["target"]).as_posix() for row in ctx.get("checks", []) if row["status"] == "已分析"}
    for index, old in enumerate(ctx["code"]):
        if not old.get("automatic") or old.get("resolved"):
            continue
        paths = {row["path"] for row in old.get("coverage", [])}
        for new in ctx["code"][index + 1:]:
            new_paths = {row["path"] for row in new.get("coverage", []) if row["complete"]
                         and row["version"] == ctx.get("reading", {}).get(row["path"], {}).get("version")}
            same_task = new.get("task") == old.get("task")
            covered = paths and paths.issubset(analysed)
            if new.get("status") == "submitted" and paths and paths.issubset(new_paths) and (same_task or covered):
                old["resolved"] = True
                break
    resolved = {gap for row in ctx["code"] if row.get("resolved") for gap in row["gaps"]}
    active = {gap for group in (ctx["code"], ctx["runs"], ctx["trace"])
              for row in group if not row.get("resolved") for gap in row["gaps"]}
    ctx["gaps"] = [gap for gap in ctx["gaps"] if gap not in resolved or gap in active]
    if resolved and not any(row.get("automatic") and not row.get("resolved")
                            for group in (ctx["code"], ctx["runs"], ctx["trace"]) for row in group):
        ctx["budget_limited"] = False


def next_action(ctx):
    """预算或已核验清单决定是否继续，不以文件数量判断调查进度。"""
    if ctx["decisions_left"] <= 0:
        return "local"
    if checks_complete(ctx):
        return "answer"
    if ctx.get("reserve_summary") and ctx["decisions_left"] == 1:
        return "answer"
    return "investigate"


def validate_answer(ctx, text):
    """普通回答不强制编号；仅指出显式编号错误，不丢弃整份回答。"""
    if not isinstance(text, str) or not text.strip():
        return "没有最终回答"
    ids = re.findall(r"\[(E\d{4,})\]", text)
    if ids and not tools.verify_citations(ctx, ids):
        return "部分引用编号未登记"
    return ""
