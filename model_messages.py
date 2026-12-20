"""保留真实工具观察，对外发送有限片段与相对路径。"""
import json
import project_files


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
    """保留 assistant/tool 配对和交接消息，不丢弃搜索结果。"""
    messages = []
    for original in history:
        message = {}
        for key in ("role", "content", "tool_calls", "tool_call_id"):
            if original.get(key) is not None:
                message[key] = original[key]
        if message["role"] == "tool":
            try:
                data = sanitize(json.loads(message["content"]))
            except (ValueError, TypeError):
                data = {"error": "工具响应格式错误"}
            message["content"] = json.dumps(data, ensure_ascii=False)
        elif isinstance(message.get("content"), str):
            message["content"] = project_files.redact(message["content"])
        messages.append(message)
    if len(json.dumps(messages, ensure_ascii=False)) > 160000:
        raise ValueError("调查消息超过 160000 字符上限，请缩小范围后重新调查")
    budget = {"剩余决策": ctx["decisions_left"], "剩余交接": ctx["handoffs_left"],
              "剩余退回": ctx["returns_left"]}
    messages.append({"role": "user", "content": "调查预算 " + json.dumps(budget, ensure_ascii=False)})
    return messages
