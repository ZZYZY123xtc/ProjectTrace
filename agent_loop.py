"""官方 Swarm 执行循环；应用层只负责权限、预算和批次校验。"""
import json
import re
import time
from copy import copy
from types import SimpleNamespace
from swarm import Swarm
from swarm.types import Response
from openai.types.chat import ChatCompletionMessage
import agents
import agent_state
import model_messages
import tools
import report
import deliveries
import reading
from events import ClientDisconnected, event_sink


def guard(agent, name, args, ctx):
    """无副作用的前置检查，拒绝时绝不执行业务函数。"""
    if not isinstance(args, dict):
        return "工具参数必须是对象"
    if agent.name == "Manager" and ctx.get("closing"):
        return "已进入收尾阶段，请直接汇总已交付结论与缺口，不再调用工具或派单"
    if agent.name != "Manager" and ctx.get("summarizing") and name != "transfer_to_manager":
        return "已进入成果整理阶段，停止搜索；请用 transfer_to_manager 一并提交 findings、摘要和缺口"
    if name not in [fn.__name__ for fn in agent.functions]:
        return "工具或交接未授权"
    if name == "plan_checks":
        return agent_state.validate_checks(ctx, args)
    if name == "record_findings":
        if set(args) != {"findings"} or not args["findings"]:
            return "仅接受 findings 参数"
        return deliveries.validate_findings(ctx, agent.name, args["findings"])
    if not name.startswith("transfer_to_"):
        try:
            clean = tools.validate(agent.name, name, args)
            if name in {"search_text", "search_files", "list_directory", "inspect_runs"}:
                clean.setdefault("path", ".")
            tools.authorize_path(ctx, agent.name, name, clean)
        except (ValueError, OSError) as error:
            return str(error)
        return ""
    if ctx["handoffs_left"] <= 0:
        return "交接次数已达上限"
    if agent.name == "Manager":
        allowed = {"question", "scope", "read_mode"} if name == "transfer_to_code" else {"question", "scope"}
        if not {"question", "scope"}.issubset(args) or set(args) - allowed:
            return "派单必须包含 question 和 scope；Code 可额外指定 read_mode"
        if "read_mode" in args and args["read_mode"] not in ("whole", "fragment"):
            return "read_mode 只能是 whole 或 fragment"
        if any(type(value) is not str or not value.strip() or len(value) > 1000 for value in args.values()):
            return "派单问题和范围必须为有限非空文本"
        try:
            path = tools.project_files.safe_path(ctx["root"], args["scope"])
            if not path.is_dir() or any(part.startswith(".") for part in path.relative_to(ctx["root"]).parts):
                return "派单范围必须是项目内非隐藏目录"
        except (ValueError, OSError) as error:
            return str(error)
        target = name.removeprefix("transfer_to_")
        if ctx[target if target != "run" else "runs"] and ctx["returns_left"] <= 0:
            return "补查次数已达上限"
        if ctx["handoffs_left"] < 2:
            return "剩余交接不足以派出并交回"
    else:
        if not {"summary", "evidence_ids", "gaps"}.issubset(args) or set(args) - {"summary", "evidence_ids", "gaps", "findings"}:
            return "交付必须包含 summary、evidence_ids、gaps；可附加 findings"
        if type(args["summary"]) is not str or not args["summary"].strip():
            return "summary 必须为非空字符串"
        if len(args["summary"]) > 2000:
            return f"summary 超过 2000 字符（当前 {len(args['summary'])}）；请压缩摘要，将详细分析分项放入 findings"
        for key in ("evidence_ids", "gaps"):
            if type(args[key]) is not list:
                return f"{key} 必须为字符串数组"
            if len(args[key]) > 40:
                return f"{key} 最多 40 项（当前 {len(args[key])}）；请选择关键引用或合并缺口"
            for index, value in enumerate(args[key]):
                if type(value) is not str:
                    return f"{key}[{index}] 必须为字符串"
                if len(value) > 1000:
                    return f"{key}[{index}] 超过 1000 字符（当前 {len(value)}）"
        owned = deliveries.owned_ids(ctx, agent.name)
        cited = set(re.findall(r"\[(E\d{4,})\]", args["summary"]))
        if not (set(args["evidence_ids"]) | cited).issubset(owned):
            return "不能提交未由本岗取得的证据编号"
        if not args["evidence_ids"] and not any(v.strip() for v in args["gaps"]):
            return "没有证据时必须明确缺证"
        return deliveries.validate_delivery(ctx, agent.name, args)
    return ""


def choose_message(provider, agent, history, ctx):
    message = provider(agent, history, ctx)
    if isinstance(message, tuple):
        return model_messages.tool_message(*message, len(history))
    return message


class ProjectSwarm(Swarm):
    """保留官方执行和 Result.agent 交接，不另写循环。"""

    def __init__(self, provider, on_event=None):
        self.provider = provider
        self.seen = {}
        self.batch_error = ""
        self.events = event_sink(on_event)
        self.context = None
        self.history = []

    def get_chat_completion(self, agent, history, context_variables, **options):
        ctx = context_variables
        self.context, self.history = ctx, history
        ctx["active_agent"] = agent.name
        agent_state.refresh_checks(ctx)
        agent_state.refresh_recovery(ctx)
        action = agent_state.next_action(ctx)
        checked = agent_state.checks_complete(ctx)
        ctx["closing"] = action == "answer" and agent.name == "Manager"
        specialist = agent.name != "Manager"
        progress = (len([row for row in deliveries.current(ctx, agent.name) if row["kind"] != "unknown"]),
                    sum(end - start + 1 for row in ctx.get("reading", {}).values() for start, end in row["ranges"]))
        if specialist and ctx.get("last_progress") is not None:
            ctx["no_progress_rounds"] = ctx.get("no_progress_rounds", 0) + 1 if progress == ctx["last_progress"] else 0
        ctx["last_progress"] = progress if specialist else None
        ctx["summarizing"] = bool(specialist and (
            ctx.get("assignment_steps_left", 4) <= 0 or ctx.get("no_progress_rounds", 0) >= 2
            or (ctx.get("reserve_summary") and ctx["decisions_left"] <= 2)))
        return_early = specialist and (action == "answer" or ctx.get("summary_attempted"))
        if ctx["decisions_left"] <= 0:
            ctx["stop"] = "决策预算已耗尽（达到次数上限），调查未完成"
            self.events.emit(agent.name, "budget", "exhausted", summary=ctx["stop"])
            if agent.name != "Manager":
                ctx["automatic_delivery"] = True
                message = model_messages.tool_message("transfer_to_manager",
                    report.partial_delivery(ctx, agent.name, "调查预算耗尽"), len(history))
            else:
                ctx["answer"] = report.complete_answer(ctx)
                message = ChatCompletionMessage(role="assistant", content=ctx["answer"])
        elif return_early:
            ctx["automatic_delivery"] = not checked
            reason = "原问题清单已核实" if checked else (
                "为 Manager 预留最后一次汇总决策" if action == "answer" else "成果整理未能有效交付，使用已保存成果")
            ctx["budget_limited"] = not checked or ctx.get("budget_limited", False)
            self.events.emit(agent.name, "closing" if checked else "budget",
                             "completed" if checked else "exhausted", summary=reason + "，交回已取得成果")
            delivery = report.partial_delivery(ctx, agent.name, reason)
            if checked:
                delivery["gaps"] = []
            message = model_messages.tool_message("transfer_to_manager", delivery, len(history))
        else:
            ctx["decisions_left"] -= 1
            if agent.name != "Manager":
                if ctx["summarizing"]:
                    ctx["summary_attempted"] = True
                else:
                    ctx["assignment_steps_left"] -= 1
            request_agent = agent
            if ctx["summarizing"]:
                request_agent = copy(agent)
                request_agent.functions = [agents.transfer_to_manager]
                request_agent.instructions = (agent.instructions +
                    "现在进行一次成果整理，停止搜索。请仅用 transfer_to_manager 提交本任务的具体结论、"
                    "findings、证据编号与尚缺材料；不能以工具次数代替成果，不能从静态输出推断实际成功。")
                self.events.emit(agent.name, "closing", "started", summary="停止搜索，整理本岗成果后交回")
            if ctx["closing"]:
                request_agent = copy(agent)
                request_agent.functions = []
                request_agent.instructions = (agents.manager_agent.instructions +
                    "现在仅汇总已交付成果，直接回答原问题并注明未核验项，不再调用工具或派单。")
            self.events.emit(agent.name, "decision", "started", summary="正在依据已有证据决定下一步")
            begin = time.perf_counter()
            try:
                message = choose_message(self.provider, request_agent, history, ctx)
            except ClientDisconnected:
                raise
            except Exception as error:
                self.events.emit(agent.name, "decision", "failed",
                                 ms=(time.perf_counter() - begin) * 1000, summary="本次决策未完成")
                if ctx["closing"]:
                    ctx["gaps"].append("最终模型汇总失败，已用本地已核验结果交付；未核验内容仍是缺口")
                    ctx["failure"] = getattr(error, "detail", {})
                    ctx["answer"] = report.complete_answer(ctx)
                    ctx["stop"] = "最终汇总失败，已本地交付阶段性回答，调查未完成"
                    self.batch_error = ""
                    return SimpleNamespace(choices=[SimpleNamespace(message=ChatCompletionMessage(
                        role="assistant", content=ctx["answer"]))])
                if ctx["summarizing"]:
                    ctx["budget_limited"] = True
                    ctx["automatic_delivery"] = True
                    ctx["failure"] = getattr(error, "detail", {})
                    message = model_messages.tool_message("transfer_to_manager",
                        report.partial_delivery(ctx, agent.name, "成果整理请求失败，保留已保存发现"), len(history))
                    self.batch_error = ""
                    return SimpleNamespace(choices=[SimpleNamespace(message=message)])
                raise
            self.events.emit(agent.name, "decision", "completed",
                             ms=(time.perf_counter() - begin) * 1000, summary="已收到本次决策")
            if ctx["closing"] and message.tool_calls:
                ctx["gaps"].append("最终汇总返回了工具调用，未执行；已用本地核验结果交付")
                ctx["answer"] = report.complete_answer(ctx)
                ctx["stop"] = "最终汇总无效，已本地交付阶段性回答，调查未完成"
                self.batch_error = ""
                return SimpleNamespace(choices=[SimpleNamespace(message=ChatCompletionMessage(
                    role="assistant", content=ctx["answer"]))])
            if not message.tool_calls and agent.name != "Manager":
                message = model_messages.tool_message("delivery_required", {}, len(history))
            elif not message.tool_calls:
                warning = agent_state.validate_answer(ctx, message.content)
                if warning:
                    ctx["gaps"].append(warning)
                    if ctx["closing"]:
                        ctx["answer"] = report.complete_answer(ctx)
                        ctx["stop"] = "最终汇总引用无效，已本地交付阶段性回答，调查未完成"
                        self.batch_error = ""
                        return SimpleNamespace(choices=[SimpleNamespace(message=ChatCompletionMessage(
                            role="assistant", content=ctx["answer"]))])
                ctx["answer"] = report.complete_answer(ctx, message.content or "")
                ctx["stop"] = "调查完成，部分内容待核实" if warning or ctx["gaps"] else "调查完成"
                if (ctx["closing"] and not checked) or ctx.get("budget_limited"):
                    ctx["stop"] = "决策预算收尾，已汇总现有成果，调查未完成"
                if any(not row["complete"] and row["read_mode"] == "whole" for row in ctx.get("reading", {}).values()):
                    ctx["stop"] = "调查未完成，仍有脚本未完整覆盖；已交回部分成果"
                elif checked and all(row["kind"] == "static_analysis" for row in ctx["checks"]) and not warning and not ctx.get("budget_limited"):
                    ctx["stop"] = "静态代码分析已完成；实际运行与文件生成情况未核验"
                message = ChatCompletionMessage(role="assistant", content=ctx["answer"])
        self.batch_error = self.check_calls(message, agent, ctx) if message.tool_calls else ""
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    def check_calls(self, message, agent, ctx):
        """交接必须独占一批，混合批次整批拒绝并允许纠正。"""
        calls = message.tool_calls
        if len(calls) > 1 and any(call.function.name.startswith("transfer_to_") for call in calls):
            return "交接必须单独调用，本批未执行，请拆分调用"
        ids = [call.id for call in calls]
        if not all(ids) or len(set(ids)) != len(ids):
            return "工具 ID 缺失或重复，本批未执行"
        for call in calls:
            try:
                json.loads(call.function.arguments)
            except (ValueError, TypeError):
                return "工具参数不是有效 JSON，本批未执行"
        return ""

    def handle_tool_calls(self, tool_calls, functions, context_variables, debug):
        ctx = context_variables
        agent = agents.AGENTS[ctx["active_agent"]]
        result = Response(messages=[], context_variables={})
        for call in tool_calls:
            name = call.function.name
            args = {} if self.batch_error else json.loads(call.function.arguments)
            key = (agent.name, name, json.dumps(args, sort_keys=True))
            reason = self.batch_error or guard(agent, name, args, ctx)
            if not reason and agent.name == "Code" and name in {"read_file", "inspect_script"}:
                try:
                    _, version, effective = reading.plan(ctx, name, tools.validate(agent.name, name, args))
                    key = (agent.name, name, json.dumps(effective, sort_keys=True), version)
                except (ValueError, OSError) as error:
                    reason = str(error)
            if not reason and not name.startswith("transfer_to_") and self.seen.get(key) == len(ctx["evidence"]):
                reason = "重复动作且无新证据，请修改调查范围或交回缺证"
            if reason:
                result.messages.append({"role": "tool", "tool_call_id": call.id,
                    "content": json.dumps({"ok": False, "error": reason}, ensure_ascii=False)})
                ctx["history"].append({"role": agent.name, "tool": "拒绝", "status": "失败", "ms": 0, "evidence_ids": []})
                self.events.emit(agent.name, "tool", "failed",
                                 tool=name if name in tools.TOOLS else "拒绝",
                                 summary="调用被拒绝：" + tools.project_files.redact(reason))
                continue
            target = name.removeprefix("transfer_to_")
            repeated = agent.name == "Manager" and name.startswith("transfer_to_") and bool(ctx[target if target != "run" else "runs"])
            summary = tool_summary(ctx, agent.name, name, args)
            self.events.emit(agent.name, "tool", "started", tool=name, summary=summary)
            begin = time.perf_counter()
            try:
                partial = super().handle_tool_calls([call], functions, ctx, debug)
            except ClientDisconnected:
                raise
            except Exception:
                self.events.emit(agent.name, "tool", "failed", tool=name,
                                 ms=(time.perf_counter() - begin) * 1000, summary="工具异常，本次未完成")
                raise
            elapsed = (time.perf_counter() - begin) * 1000
            data = json.loads(partial.messages[0]["content"])
            ok = bool(partial.agent) if name.startswith("transfer_to_") else data.get("ok", False)
            ids = data.get("evidence_ids", [])
            tool_payload = data.get("data")
            progress_info = tool_payload.get("reading_progress") if isinstance(tool_payload, dict) else None
            completion_summary = "已完成本次调用" if ok else "工具未完成，详情保留在本地调查记录"
            if progress_info:
                completion_summary = tools.project_files.redact(reading.describe(progress_info))
            self.events.emit(agent.name, "tool", "completed" if ok else "failed", tool=name,
                             ms=elapsed, evidence_ids=ids,
                             summary=completion_summary)
            self.seen[key] = len(ctx["evidence"])
            result.messages.extend(partial.messages)
            result.context_variables.update(partial.context_variables)
            agent_state.refresh_checks(ctx)
            if partial.agent:
                if agent.name != "Manager":
                    delivery = ctx[{"Code": "code", "Run": "runs", "Trace": "trace"}[agent.name]][-1]
                    delivery["automatic"] = ctx.pop("automatic_delivery", False)
                    agent_state.refresh_checks(ctx)
                    agent_state.refresh_recovery(ctx)
                ctx["handoffs_left"] -= 1
                if repeated:
                    ctx["returns_left"] -= 1
                if agent.name == "Manager":
                    ctx["assignment_start"] = len(ctx["observations"])
                    ctx["assignment_steps_left"] = 4
                    ctx["summary_attempted"] = False
                    ctx["no_progress_rounds"] = 0
                    ctx["last_progress"] = None
                result.agent = partial.agent
                ctx["history"].append({"role": agent.name, "action": "handoff",
                    "target": partial.agent.name, "evidence_ids": [], "ms": 0})
                self.events.emit(agent.name, "handoff", "completed", tool=name,
                                 target=partial.agent.name, ms=elapsed, evidence_ids=ids,
                                 summary=f"{agent.name} → {partial.agent.name}",
                                 delivery_status=(ctx[{"Code": "code", "Run": "runs", "Trace": "trace"}[agent.name]][-1]["status"]
                                                  if agent.name != "Manager" else "assigned"))
        return result


def tool_summary(ctx, role, name, args):
    """只展示已授权、已解析的相对路径或数字任务号，不发送完整参数与正文。"""
    labels = {"read_file": "读取文本片段", "inspect_script": "检查静态代码",
              "plan_checks": "登记原问题核验清单",
              "record_findings": "保存本岗分析成果",
              "inspect_job": "核对任务记录", "inspect_runs": "审计运行记录",
              "search_text": "检索本岗文本", "search_files": "检索文件属性",
              "list_directory": "浏览目录元数据", "compare_versions": "核对版本快照",
              "trace_report": "追踪报告引用", "analyze_impact": "分析变更影响"}
    if name.startswith("transfer_to_"):
        return "提交岗位交接"
    label = labels.get(name, "调用只读工具")
    for key in ("path", "script", "report"):
        if key in args:
            path = tools.project_files.safe_path(ctx["root"], args[key])
            location = path.relative_to(ctx["root"]).as_posix()
            return label + " · " + tools.project_files.redact(location)[:120]
    if name == "inspect_job" and re.fullmatch(r"\d{1,20}(?:_\d{1,20})?", args["job_id"]):
        return label + " · " + args["job_id"]
    return label


def investigate(root, question, choose=None, mode="模型工具调用", steps=20, on_event=None):
    if choose is None:
        raise ValueError("未启用模型调查；CLI 请显式选择 --mode model，Web 请使用 --allow-model 启动并确认发送")
    if not 1 <= steps <= 40:
        raise ValueError("调查预算需在 1 到 40 次决策之间")
    client = ProjectSwarm(choose, on_event)
    try:
        return client.run(agent=agents.manager_agent,
            messages=[{"role": "user", "content": question}],
            context_variables=agent_state.start(root, question, mode, steps))
    except Exception as error:
        if client.context is not None:
            ctx = client.context
            ctx["stop"] = "调查中断，已保留已完成步骤"
            ctx["gaps"].append("后续调查未完成，不能视为完整结论")
            ctx["answer"] = report.complete_answer(ctx)
            ctx.update(framework="OpenAI Swarm", messages=client.history[1:])
            error.context = ctx
        raise


def run(root, question, choose=None, mode="模型工具调用", steps=20, on_event=None):
    response = investigate(root, question, choose, mode, steps, on_event)
    ctx = response.context_variables
    ctx.update(active_agent=response.agent.name, framework="OpenAI Swarm", messages=response.messages)
    return ctx
