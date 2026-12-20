"""通用离线浏览基线，不模拟开放式科研理解。"""
import json
from openai.types.chat import ChatCompletionMessage


def message(name, args, number):
    """构造标准函数调用消息，由官方 Swarm 执行。"""
    call = {"id": f"offline_{number}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}
    return ChatCompletionMessage(role="assistant", tool_calls=[call])


def decide(agent, history, ctx):
    """所有问题都先浏览根目录，再交复核，离线模式仅返回结构化清单。"""
    if not ctx["observations"]:
        return message("list_directory", {}, len(history))
    if agent.name != "Reviewer":
        return message("transfer_to_reviewer", {}, len(history))
    ids = list(ctx["evidence"])
    citation = "[" + ids[0] + "]" if ids else ""
    text = ("已列出项目根目录。离线模式提供文件观察，不推断科研目的或实际运行顺序；"
            "完整调查请使用联网模型或手工调用通用工具。" + citation)
    return ChatCompletionMessage(role="assistant", content=text)
