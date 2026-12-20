"""官方 Swarm 负责循环和交接，ProjectTrace 检查预算、权限与引用。"""
import json
import time
from types import SimpleNamespace

from swarm import Swarm
from swarm.types import Response
from openai.types.chat import ChatCompletionMessage

import agents
import agent_state
import offline
import tools
import report


def guard(agent, name, args, ctx):
    """调用前检查函数白名单和交接预算，不手动切换 Agent。"""
    if not isinstance(args, dict):
        return "工具参数必须是对象"
    transfer = name.startswith("transfer_to_")
    if name not in [fn.__name__ for fn in agent.functions]:
        return "非法交接对象" if transfer else "工具未授权"
    if not transfer:
        try:
            tools.validate(agent.name, name, args)
        except ValueError as error:
            return str(error)
        return ""
    if args:
        return "交接函数不接受参数"
    if not ctx["handoffs_left"]:
        return "交接次数已达上限"
    if agent.name == "Reviewer":
        if not ctx["returns_left"]:
            return "退回复核次数已达上限"
        ctx["returns_left"] -= 1
    ctx["handoffs_left"] -= 1
    return ""


def choose_message(provider, agent, history, ctx):
    """让决策源看到官方完整消息；测试也可返回函数名与参数。"""
    message = provider(agent, history, ctx)
    if isinstance(message, tuple):
        name, args = message
        return offline.message(name, args, len(history))
    return message


class ProjectSwarm(Swarm):
    """复用官方执行机制，仅在取得决策时加应用约束。"""

    def __init__(self, provider):
        self.provider = provider
        self.seen = {}
        self.previous = []

    def get_chat_completion(self, agent, history, context_variables, **options):
        """接收模型的真实消息，保留带引用的最终回答。"""
        ctx = context_variables
        ctx["active_agent"] = agent.name
        for key in self.previous:
            self.seen[key] = len(ctx["evidence"])
        if ctx["decisions_left"] <= 0:
            ctx["answer"] = report.complete_answer(ctx)
            message = ChatCompletionMessage(role="assistant", content=ctx["answer"])
            return SimpleNamespace(choices=[SimpleNamespace(message=message)])
        ctx["decisions_left"] -= 1
        begin = time.perf_counter()
        message = choose_message(self.provider, agent, history, ctx)
        if message.tool_calls:
            reason, target = self.check_calls(message, agent, ctx)
        else:
            warning = agent_state.validate_answer(ctx, message.content)
            if warning:
                ctx["gaps"].append(warning)
            target = ""
            ctx["answer"] = report.complete_answer(ctx, message.content or "")
            reason = "调查完成" if not warning else "调查完成，部分内容待核实"
        if reason or target:
            ctx["history"].append({"role": agent.name, "action": "finish" if reason else "handoff",
                                   "target": target, "evidence_ids": [],
                                   "ms": round((time.perf_counter() - begin) * 1000, 2)})
        if reason:
            ctx["stop"] = reason
            if not ctx["answer"]:
                ctx["answer"] = report.complete_answer(ctx)
            message = ChatCompletionMessage(role="assistant", content=ctx["answer"] or reason)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    def check_calls(self, message, agent, ctx):
        """先校验整批，再由官方 Swarm 顺序执行并关联每个调用 ID。"""
        keys, ids = [], set()
        for call in message.tool_calls:
            fn = call.function
            try:
                args = json.loads(fn.arguments)
            except (ValueError, TypeError):
                return "工具参数不是有效 JSON，本批未执行", ""
            if not call.id or call.id in ids:
                return "工具调用 ID 缺失或重复，本批未执行", ""
            ids.add(call.id)
            key = (agent.name, fn.name, json.dumps(args, sort_keys=True))
            if key in keys or self.seen.get(key) == len(ctx["evidence"]):
                return "重复动作且无新证据，本批未执行", ""
            keys.append(key)
        self.previous = keys
        return "", ""

    def handle_tool_calls(self, tool_calls, functions, context_variables, debug):
        """单个参数错误作为该调用的结果返回，其他调用继续由 Swarm 执行。"""
        ctx = context_variables
        agent = {"Explorer": agents.explorer_agent, "Analyst": agents.analyst_agent,
                 "Reviewer": agents.reviewer_agent}[ctx["active_agent"]]
        result = Response(messages=[], context_variables={})
        for call in tool_calls:
            name = call.function.name
            args = json.loads(call.function.arguments)
            reason = guard(agent, name, args, ctx)
            if reason:
                error = tools.call_tool(ctx, agent.name, name, args)
                error["error"] = reason
                result.messages.append({"role": "tool", "tool_call_id": call.id,
                                        "content": json.dumps(error, ensure_ascii=False)})
                continue
            partial = super().handle_tool_calls([call], functions, ctx, debug)
            result.messages.extend(partial.messages)
            result.context_variables.update(partial.context_variables)
            if partial.agent:
                result.agent = partial.agent
                ctx["history"].append({"role": agent.name, "action": "handoff",
                    "target": partial.agent.name, "evidence_ids": [], "ms": 0})
        return result


def investigate(root, question, choose=offline.decide, mode="离线浏览", steps=20):
    """返回官方 Response；调用方可更换决策源，默认完全离线。"""
    if not 1 <= steps <= 40:
        raise ValueError("调查预算需在 1 到 40 次决策之间")
    client = ProjectSwarm(choose)
    context = agent_state.start(root, question, mode, steps)
    return client.run(agent=agents.explorer_agent,
                      messages=[{"role": "user", "content": question}],
                      context_variables=context)


def run(root, question, choose=offline.decide, mode="离线浏览", steps=20):
    """保留 UI 的字典接口，并保留官方生成的消息以便审计。"""
    response = investigate(root, question, choose, mode, steps)
    ctx = response.context_variables
    ctx["active_agent"] = response.agent.name
    ctx["framework"] = "OpenAI Swarm"
    ctx["messages"] = response.messages
    return ctx
