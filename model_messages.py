"""保留真实工具观察，对外发送有限片段与相对路径。"""
import json
from openai.types.chat import ChatCompletionMessage
import project_files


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
    deliveries = {}
    for key in ("code", "runs", "trace"):
        if role not in ("Manager", "Trace"):
            continue
        deliveries[key] = [{field: delivery[field] for field in ("summary", "evidence_ids", "gaps")}
                           for delivery in ctx[key]]
        if role == "Trace":
            for item, delivery in zip(deliveries[key], ctx[key]):
                item["records"] = [{"data": {k: v for k, v in record["data"].items()
                                    if k in {"script", "items", "issues", "assumptions", "record", "records"}},
                                    "evidence_ids": record["evidence_ids"]}
                                   for record in delivery["records"]]
    ids = {key for group in deliveries.values() for item in group for key in item["evidence_ids"]}
    sources = {key: ctx["evidence"][key] for key in ids if key in ctx["evidence"]}
    task = ctx["task"][-1] if ctx["task"] and role != "Manager" else None
    messages.append({"role": "user", "content": "本岗任务及已交付成果 " + json.dumps(
        sanitize({"task": task, "deliveries": deliveries, "sources": sources,
                  "checks": ctx.get("checks", [])}), ensure_ascii=False)})
    if len(json.dumps(messages, ensure_ascii=False)) > 160000:
        raise ValueError("调查消息超过 160000 字符上限，请缩小范围后重新调查")
    budget = {"剩余决策": ctx["decisions_left"], "剩余交接": ctx["handoffs_left"],
              "剩余退回": ctx["returns_left"], "本岗剩余决策": ctx.get("assignment_steps_left", 4),
              "阶段": "仅汇总已交付成果，直接回答并注明缺口" if ctx.get("closing") else "按需调查，避免可选扩展"}
    if "decision_limit" in ctx:
        budget.update({"总决策": ctx["decision_limit"], "已用决策": ctx["decision_limit"] - ctx["decisions_left"]})
    messages.append({"role": "user", "content": "调查预算 " + json.dumps(budget, ensure_ascii=False)})
    return messages
