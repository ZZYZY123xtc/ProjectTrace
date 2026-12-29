"""专业岗的持续成果：事实候选和模型分析分开保存，不把结构校验当作语义证明。"""
import re
import project_files
import reading


KINDS = {"Code": "static_candidate", "Run": "execution_record", "Trace": "reference_candidate"}


def finding_schema():
    return {"type": "object", "properties": {
        "kind": {"type": "string", "enum": list(KINDS.values()) + ["unknown"]},
        "conclusion": {"type": "string"},
        "evidence_ids": {"type": "array", "items": {"type": "string"}}},
        "required": ["kind", "conclusion", "evidence_ids"], "additionalProperties": False}


def current(ctx, role):
    return [item for item in ctx.get("findings", [])
            if item["role"] == role and item["assignment"] == len(ctx["task"]) and not item.get("stale")]


def owned_ids(ctx, role):
    ids = {key for obs in ctx["observations"][ctx.get("assignment_start", 0):]
           if obs["role"] == role and obs["result"]["ok"] for key in obs["result"]["evidence_ids"]}
    if role == "Trace":
        ids.update(key for group in (ctx["code"], ctx["runs"]) for item in group for key in item["evidence_ids"])
    if role == "Code":
        scope = ctx["root"] / (ctx["task"][-1]["scope"] if ctx["task"] else ".")
        for row in ctx.get("reading", {}).values():
            if (ctx["root"] / row["path"]).is_relative_to(scope):
                ids.update(row["evidence_ids"])
        ids = {key for key in ids if not ctx["evidence"].get(key, {}).get("version") or
               ctx.get("reading", {}).get(ctx["evidence"][key]["file"], {}).get("version") == ctx["evidence"][key]["version"]}
    return ids


def validate_findings(ctx, role, findings):
    if role not in KINDS or type(findings) is not list or len(findings) > 12:
        return "成果只能由专业岗提交，每次最多 12 项"
    owned = owned_ids(ctx, role)
    for item in findings:
        if type(item) is not dict or set(item) != {"kind", "conclusion", "evidence_ids"}:
            return "成果仅接受 kind、conclusion、evidence_ids，不接受核验状态"
        if item["kind"] not in (KINDS[role], "unknown"):
            return "成果类型超出本岗职责；Code 只能交付静态候选，不能认定执行成功"
        text, ids = item["conclusion"], item["evidence_ids"]
        if type(text) is not str or not text.strip() or len(text) > 800:
            return "成果结论必须为 1 到 800 字的非空文本"
        if type(ids) is not list or len(ids) > 40 or any(type(key) is not str for key in ids):
            return "成果引用必须为最多 40 项的字符串列表"
        cited = set(re.findall(r"\[(E\d{4,})\]", text))
        if not cited.issubset(ids):
            return "结论中的引用必须同时列入 evidence_ids"
        if not (set(ids) | cited).issubset(owned & ctx["evidence"].keys()):
            return "成果不能引用未由本岗取得的证据"
        if item["kind"] != "unknown" and not any("line" in ctx["evidence"][key] for key in ids):
            return "分析结论需要正文或结构解析的行级证据，不能只凭文件清单交付"
    return ""


def store(ctx, role, items, origin="model"):
    records = ctx.setdefault("findings", [])
    for item in items:
        row = {"role": role, "assignment": len(ctx["task"]),
               "question": ctx["task"][-1]["question"] if ctx["task"] else ctx.get("question", ""),
               "kind": item["kind"], "conclusion": project_files.redact(item["conclusion"])[:800],
               "evidence_ids": list(dict.fromkeys(item["evidence_ids"]))[:40], "origin": origin}
        limit = 60 if origin == "tool" else 80
        if row not in records and len(current(ctx, role)) < limit:
            records.append(row)


def capture(ctx, role, name, result):
    """从已有工具结构提取有限事实，不额外读文件、不增加模型调用。"""
    if role not in KINDS or not result["ok"]:
        return
    data, items = result["data"], []
    def add(text, sources=None):
        ids = result["evidence_ids"]
        if sources is not None:
            locations = {(row.get("file"), row.get("line")) for row in sources}
            ids = [key for key in ids if (ctx["evidence"][key].get("file"),
                                          ctx["evidence"][key].get("line")) in locations]
        if ids:
            items.append({"kind": KINDS[role], "conclusion": text, "evidence_ids": ids[:40]})
    if name == "inspect_script":
        for row in data["items"]:
            if row.get("path"):
                add(f"静态候选：{data['script']} 第 {row['line']} 行声明 {row.get('role', row['type'])} "
                    f"{row['path']}；不证明实际执行。", [{"file": data["script"], "line": row["line"]}])
            elif row.get("role") == "输出":
                add(f"未解析输出：{data['script']} 第 {row['line']} 行 {row.get('function', '')} 的目标为 "
                    f"{row.get('expression') or '未指定路径'}；静态表达式，无法确定文件名。",
                    [{"file": data["script"], "line": row["line"]}])
    elif name == "inspect_runs":
        for row in data["records"]:
            command = row.get("command") or {}
            script = command.get("script") or "脚本未绑定"
            text = f"执行记录 {row['id']}：{row['run_status']}；脚本 {script}。"
            if row.get("errors"):
                text += "记录错误：" + "；".join(row["errors"])
            add(text, row.get("evidence", []))
    elif name == "inspect_job":
        text = f"任务 {data['id']}：{data['run_status']}。"
        errors = data.get("record", {}).get("errors", [])
        if errors:
            text += "记录错误：" + "；".join(errors)
        add(text + "；产物存在或摘要一致不能单独证明运行成功。")
    elif name == "trace_report":
        for row in data.get("references", []):
            add(f"报告引用候选：{row.get('from', '')} → {row.get('to', '')}；"
                f"核验状态：{row.get('verification', '未知')}；候选来源：{row.get('candidates', [])}")
    store(ctx, role, items, origin="tool")


def summary(ctx, role):
    return "\n".join(item["conclusion"] for item in visible(current(ctx, role), 80) if item["kind"] != "unknown")


def visible(items, limit=20):
    """上下文优先保留专业岗分析，再补工具事实；完整成果仍在本机。"""
    return sorted((item for item in items if not item.get("stale")), key=lambda item: item.get("origin") != "model")[:limit]


def validate_delivery(ctx, role, args):
    """只有文件清单或无法形成结论时，必须明确交回缺证，不能伪装完成。"""
    findings = args.get("findings", [])
    reason = validate_findings(ctx, role, findings)
    if reason:
        return reason
    if role == "Code" and any(not row["complete"] and row["read_mode"] == "whole"
                               for row in reading.current(ctx, args["evidence_ids"])) and not args["gaps"]:
        return "整文件分析尚未覆盖末尾；请 inspect_script 完整扫描、从 next_start 续读，或在 gaps 明确部分交付"
    if any(gap.strip() for gap in args["gaps"]):
        return ""
    if findings and all(item["kind"] == "unknown" for item in findings):
        return "只有未知项时必须在 gaps 明确还缺什么，不能声明完成"
    ids = args["evidence_ids"]
    if not any("line" in ctx["evidence"].get(key, {}) for key in ids):
        return "尚无行级分析或运行证据；请补充实质成果，或在 gaps 明确仅有清单及缺少什么"
    return ""
