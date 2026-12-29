"""保留真实工具观察，对外发送有限片段与相对路径。"""
import json
from openai.types.chat import ChatCompletionMessage
import project_files
import deliveries as professional_deliveries
import reading


def tool_message(name, args, number):
    """构造标准工具消息，供测试注入和预算耗尽后的正式交回使用。"""
    call = {"id": f"call_{number}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}
    return ChatCompletionMessage(role="assistant", tool_calls=[call])


def sanitize(value):
    """递归处理工具数据，剔除命令原文并限制文本与集合大小。"""
    if isinstance(value, str):
        return project_files.redact(value)[:800]
    if isinstance(value, list):
        items = [sanitize(item) for item in value[:80]]
        if len(value) > 80:
            items.append({"omitted_items": len(value) - 80, "note": "缩小查询范围继续调查"})
        return items
    if isinstance(value, dict):
        return {key: sanitize(item) for key, item in value.items()
                if key not in ("commands", "text_full", "api_key", "token")}
    return value


def summary_history(messages, limit=60000):
    """整理时保留预算内的完整调用批次；省略范围明确告知，原始历史不修改。"""
    groups = []
    for message in messages:
        if message["role"] == "tool" and groups and groups[-1][0]["role"] == "assistant":
            groups[-1].append(message)
        else:
            groups.append([message])
    selected, used, omitted = [], 0, 0
    for group in reversed(groups):
        size = len(json.dumps(group, ensure_ascii=False))
        if used + size <= limit:
            selected.append(group)
            used += size
        else:
            omitted += 1
    output = [message for group in reversed(selected) for message in group]
    if omitted:
        output.append({"role": "user", "content": f"整理上下文省略了 {omitted} 个消息批次，完整记录保留本机。"
                       "请结合持续成果，仅总结可见证据；省略部分不能视为已经核实。"})
    return output


def prepare(history, ctx):
    """本岗保留完整调用配对，跨岗通过任务单和成果传递，不伪造调用参数。"""
    messages = []
    owner = "Manager"
    role = ctx["active_agent"]
    for original in history:
        if original["role"] == "assistant":
            owner = original.get("sender", "Manager")
        # 其他岗位的整组调用只留在本机；不能改成 arguments={} 后冒充历史调用。
        if original["role"] in {"assistant", "tool"} and owner != role:
            continue
        message = {key: original[key] for key in ("role", "content", "tool_calls", "tool_call_id")
                   if original.get(key) is not None}
        if message["role"] == "tool":
            try:
                data = json.loads(message["content"])
                message["content"] = json.dumps(sanitize(data), ensure_ascii=False)
            except (ValueError, TypeError):
                message["content"] = "工具响应格式错误"
        elif isinstance(message.get("content"), str):
            message["content"] = project_files.redact(message["content"])
        messages.append(message)
    if ctx.get("summarizing"):
        messages = summary_history(messages)
    deliveries = {}
    for key in ("code", "runs", "trace"):
        if role not in ("Manager", "Trace"):
            continue
        deliveries[key] = [{field: delivery[field] for field in ("summary", "evidence_ids", "gaps")}
                           for delivery in ctx[key]]
        for item, delivery in zip(deliveries[key], ctx[key]):
            item["findings"] = professional_deliveries.visible(delivery.get("findings", []))
            item["coverage"] = [{**reading.public(row), "stale":
                ctx.get("reading", {}).get(row["path"], {}).get("version", row["version"]) != row["version"]}
                for row in delivery.get("coverage", [])]
            item["status"] = delivery.get("status", "submitted")
            item["resolved"] = delivery.get("resolved", False)
            if item["resolved"]:
                item["gaps"] = []
                item["status"] = "历史自动交回，已由补查覆盖；不再作为活动缺口"
        if role == "Trace":
            for item, delivery in zip(deliveries[key], ctx[key]):
                item["records"] = [{"data": {k: v for k, v in record["data"].items()
                                    if k in {"script", "items", "issues", "assumptions", "record", "records"}},
                                    "evidence_ids": record["evidence_ids"]}
                                   for record in delivery["records"]]
    ids = {key for group in deliveries.values() for item in group for key in item["evidence_ids"]}
    ids.update(key for group in deliveries.values() for item in group
               for finding in item["findings"] for key in finding["evidence_ids"])
    ids.update(key for group in deliveries.values() for item in group
               for row in item["coverage"] for output in row["outputs"] for key in output["evidence_ids"])
    if role != "Manager":
        ids.update(key for item in professional_deliveries.visible(professional_deliveries.current(ctx, role)) for key in item["evidence_ids"])
    sources = {key: ctx["evidence"][key] for key in ids if key in ctx["evidence"]}
    task = ctx["task"][-1] if ctx["task"] and role != "Manager" else None
    messages.append({"role": "user", "content": "本岗任务及已交付成果 " + json.dumps(
        sanitize({"task": task, "deliveries": deliveries, "sources": sources,
                  "本岗持续成果": professional_deliveries.visible(professional_deliveries.current(ctx, role)) if role != "Manager" else [],
                  "Code阅读进度": [reading.public(row) for row in ctx.get("reading", {}).values()] if role == "Code" else [],
                  "checks": ctx.get("checks", [])}), ensure_ascii=False)})
    if len(json.dumps(messages, ensure_ascii=False)) > 160000:
        raise ValueError("调查消息超过 160000 字符上限，请缩小范围后重新调查")
    budget = {"剩余决策": ctx["decisions_left"], "剩余交接": ctx["handoffs_left"],
              "剩余退回": ctx["returns_left"], "本岗剩余决策": ctx.get("assignment_steps_left", 4),
              "阶段": "仅汇总已交付成果，直接回答并注明缺口" if ctx.get("closing") else "按需调查，避免可选扩展"}
    if "decision_limit" in ctx:
        budget.update({"总决策": ctx["decision_limit"], "已用决策": ctx["decision_limit"] - ctx["decisions_left"]})
    if ctx.get("summarizing"):
        budget["阶段"] = "成果整理：停止搜索，仅用 transfer_to_manager 提交结论、findings 和缺口"
    messages.append({"role": "user", "content": "调查预算 " + json.dumps(budget, ensure_ascii=False)})
    return messages
