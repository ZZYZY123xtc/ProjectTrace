"""与问法无关的调查状态和最终引用检查。"""
import re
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
                "budget_limited": False,
                "checks": [],
                "decision_limit": steps,
                "answer": "", "stop": "决策次数已达上限"})
    return ctx


def check_items_schema():
    """只允许声明待核验的问题，模型不能提交核验状态、答案或证据。"""
    return {"type": "object", "properties": {
        "question": {"type": "string"},
        "kind": {"type": "string", "enum": ["job_status", "job_error", "output_success", "other"]},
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
        if item["kind"] != "other" and not re.fullmatch(r"\d{1,20}(?:_\d{1,20})?", item["target"]):
            return "任务核验必须给出精确任务号"
    return ""


def refresh_checks(ctx):
    """只用 Run 实际 inspect_job 结果中的后端事实核验，清单不接收模型结论。"""
    for item in ctx.get("checks", []):
        item.update(status="未核验", answer="", evidence_ids=[])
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


def next_action(ctx):
    """预算或已核验清单决定是否继续，不以文件数量判断调查进度。"""
    if ctx["decisions_left"] <= 0:
        return "local"
    if ctx.get("checks") and all(item["status"] == "已核实" for item in ctx["checks"]):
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
