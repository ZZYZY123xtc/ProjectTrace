"""显式启用的模型调查，保留脱敏的工具观察和跨角色消息。"""
import json
import re
import time
from urllib.parse import urlsplit

import httpx
from openai import OpenAI, APIStatusError, APITimeoutError
from swarm import Swarm
from swarm.util import function_to_json
import agents
import agent_state
import deliveries
import model_messages
from settings import read_settings
from events import ClientDisconnected, event_sink


def request_timeout(read_timeout=45):
    """连接、写入和连接池等待最多 10 秒；读取上限由启动者明确指定。"""
    if type(read_timeout) is not int or not 1 <= read_timeout <= 300:
        raise ValueError("模型读取超时需为 1 到 300 秒的整数")
    return httpx.Timeout(connect=10, read=read_timeout, write=10, pool=10)


def configured(on_event=None, read_timeout=45):
    """读取模型配置，仅为指定的学校 HTTP 接口保留特例。"""
    timeout = request_timeout(read_timeout)
    url, model, key = read_settings()
    if not (url and key and model):
        raise ValueError("请在工具目录 .env 或环境变量中配置 OPENAI_BASE_URL、OPENAI_MODEL、OPENAI_API_KEY")
    parts = urlsplit(url)
    local = parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1", "::1")
    school_http = url == "http://console.cfff.fudan.edu.cn/token/v1"
    if (not parts.hostname or parts.username is not None or parts.password is not None
            or parts.query or parts.fragment or (parts.scheme != "https" and not local and not school_http)):
        raise ValueError("模型地址需要 HTTPS、本机 HTTP 或指定 CFFF HTTP 地址，禁止内嵌凭据与查询参数")
    # CFFF 校园网接口直接连接，其他服务保留原有环境代理行为。
    trust_env = parts.hostname != "console.cfff.fudan.edu.cn"
    client = OpenAI(base_url=url, api_key=key, max_retries=0, timeout=timeout,
                    http_client=httpx.Client(trust_env=trust_env, follow_redirects=False, timeout=timeout))
    return Model(client, model, on_event)


class ResponseError(ValueError):
    """响应不完整时允许一次重试，其余异常明确报告。"""

    def __init__(self, message, retry=False):
        super().__init__(message)
        self.retry = retry


class ModelRequestError(RuntimeError):
    """只携带经过白名单筛选的诊断，不携带 SDK 原始报错或响应正文。"""

    def __init__(self, detail):
        self.detail = detail
        super().__init__(failure_message(detail))


def failure_message(detail):
    """将安全元数据转成可操作提示，不猜测某个具体字段一定有错。"""
    status = detail.get("http_status")
    messages = {
        401: "模型鉴权失败（HTTP 401）：请核对本机密钥是否有效，以及服务地址是否匹配",
        403: "模型访问被拒绝（HTTP 403）：请检查账号、项目和模型的访问权限",
        404: "模型或接口未找到（HTTP 404）：请核对模型 ID 和服务接口地址",
        429: "模型请求受限（HTTP 429）：请检查服务限流或可用额度，稍后重试",
    }
    if status in messages:
        return messages[status]
    if status in (400, 422):
        return f"模型接口拒绝请求（HTTP {status}）：请核对模型 ID、消息及工具调用格式；安全诊断见报告"
    if status is not None:
        return f"模型服务请求失败（HTTP {status}）：请查看报告中的安全诊断"
    name = detail.get("error_type")
    if name == "APITimeoutError":
        phases = {
            "connect": "连接模型服务超时：本次 HTTP 连接未及时建立",
            "read": "等待模型服务返回数据超时：HTTP 响应读取未及时完成",
            "write": "向模型服务发送请求超时：本次请求未及时发送完成",
            "pool": "等待本地 HTTP 连接池超时：未能及时取得可用连接",
        }
        return phases.get(detail.get("timeout_phase"), "模型请求超时：阶段未知，本次决策未完成")
    if name == "APIConnectionError":
        return "无法连接模型服务：请检查服务地址和当前网络连接"
    if name == "ResponseError":
        return "模型响应无效：" + (detail.get("response_issue") or "响应格式不符合接口约定")
    return f"模型请求在本地处理时失败（{name}）：请查看报告中的安全诊断"


def parse(reply):
    """接受文本或多个完整调用；截断的整批调用均不执行。"""
    if not reply.choices:
        raise ResponseError("模型没有返回 choices", retry=True)
    choice = reply.choices[0]
    calls = choice.message.tool_calls or []
    if choice.finish_reason == "length":
        raise ResponseError("模型输出截断，未执行本批调用", retry=True)
    if choice.finish_reason not in ("tool_calls", "stop"):
        raise ResponseError("模型以非正常原因结束响应")
    if not calls:
        if choice.message.content and choice.message.content.strip():
            return choice.message
        raise ResponseError("模型返回空响应，既无文本也无工具调用", retry=True)
    for call in calls:
        try:
            args = json.loads(call.function.arguments)
        except (ValueError, TypeError):
            raise ResponseError("工具参数 JSON 不完整", retry=True) from None
        if not call.function.name:
            raise ResponseError("函数名称不能为空")
    return choice.message


def timeout_phase(error):
    """只检查异常链的类型，不记录异常消息、请求地址或正文。"""
    current = error
    for _ in range(8):
        for kind, phase in ((httpx.ConnectTimeout, "connect"), (httpx.ReadTimeout, "read"),
                            (httpx.WriteTimeout, "write"), (httpx.PoolTimeout, "pool")):
            if isinstance(current, kind):
                return phase
        current = getattr(current, "__cause__", None)
        if current is None:
            break
    return "unknown" if isinstance(error, APITimeoutError) else None


def diagnostic(reply, role, number, error=None):
    """仅记录响应元数据，不记录密钥、请求正文或工具参数。"""
    choice = reply.choices[0] if reply and reply.choices else None
    calls = choice.message.tool_calls or [] if choice else []
    known = {function.__name__ for function in role.functions}
    names = [call.function.name if call.function.name in known else "<未知工具>" for call in calls]
    finish = choice.finish_reason if choice else None
    if finish not in (None, "stop", "tool_calls", "length", "content_filter", "function_call"):
        finish = "<未知原因>"
    detail = {"finish_reason": finish, "tool_call_count": len(calls), "tool_names": names,
              "agent": role.name, "request": number}
    if error is not None:
        known_errors = {"AuthenticationError", "PermissionDeniedError", "NotFoundError",
                        "BadRequestError", "UnprocessableEntityError", "RateLimitError",
                        "InternalServerError", "APIStatusError", "APIConnectionError",
                        "APITimeoutError", "APIResponseValidationError", "ResponseError",
                        "TypeError", "ValueError", "AttributeError", "KeyError", "RuntimeError"}
        name = type(error).__name__
        detail["error_type"] = name if name in known_errors else "OtherError"
        detail["http_status"] = error.status_code if isinstance(error, APIStatusError) else None
        detail["timeout_phase"] = timeout_phase(error)
        # 网关返回的 message、body、URL、headers 一律不进入诊断。
        codes = {"invalid_api_key", "model_not_found", "insufficient_quota", "rate_limit_exceeded",
                 "invalid_request_error", "invalid_function_parameters", "unsupported_parameter",
                 "context_length_exceeded", "permission_denied"}
        params = {"model", "tools", "messages", "parallel_tool_calls", "tool_choice", "stream",
                  "temperature", "max_tokens"}
        code, param = getattr(error, "code", None), getattr(error, "param", None)
        detail["error_code"] = code if isinstance(code, str) and code in codes else None
        root_param = re.split(r"[.\[]", param, maxsplit=1)[0] if isinstance(param, str) else None
        detail["parameter"] = root_param if root_param in params else None
        if isinstance(error, ResponseError):
            issues = {"模型没有返回 choices", "模型输出截断，未执行本批调用",
                      "模型以非正常原因结束响应", "模型返回空响应，既无文本也无工具调用",
                      "工具参数 JSON 不完整", "函数名称不能为空"}
            detail["response_issue"] = str(error) if str(error) in issues else None
    return detail


class RequestSwarm(Swarm):
    """保留官方工具定义，补齐其旧版转换器遗漏的字符串数组元素类型。"""

    def get_chat_completion(self, agent, history, context_variables, model_override, stream, debug):
        # 仅适配请求构造；工具执行与真实交接仍由官方 Swarm 完成。
        functions = [function_to_json(function) for function in agent.functions]
        for function in functions:
            params = function["function"]["parameters"]
            params["properties"].pop("context_variables", None)
            params["required"] = [key for key in params["required"] if key != "context_variables"]
            if function["function"]["name"] == "plan_checks":
                params["properties"]["checks"]["items"] = agent_state.check_items_schema()
            if "findings" in params["properties"]:
                params["properties"]["findings"]["items"] = deliveries.finding_schema()
            for name in ("evidence_ids", "gaps"):
                field = params["properties"].get(name)
                if field and field.get("type") == "array":
                    field["items"] = {"type": "string"}
        instructions = agent.instructions(context_variables) if callable(agent.instructions) else agent.instructions
        options = {"model": model_override or agent.model,
                   "messages": [{"role": "system", "content": instructions}] + history,
                   "tools": functions or None, "tool_choice": agent.tool_choice, "stream": stream}
        if functions:
            options["parallel_tool_calls"] = agent.parallel_tool_calls
        return self.client.chat.completions.create(**options)


class Model:
    """每次调查独立持有 SDK 连接和用量计数，复用官方 Swarm 工具定义。"""

    def __init__(self, client, name, on_event=None):
        self.swarm = RequestSwarm(client=client)
        self.name = name
        self.events = event_sink(on_event)
        self.stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                      "unknown_usage": 0, "diagnostics": []}
        timeout = getattr(client, "timeout", None)
        if isinstance(timeout, httpx.Timeout):
            self.stats["timeouts"] = {name: getattr(timeout, name) for name in ("connect", "read", "write", "pool")}

    def ask(self, role, messages, allow_retry=True):
        """只提交指定角色和脱敏消息，统计请求及接口实际返回的 Token。"""
        for attempt in range(2):
            # 回调会检查客户端是否断开；每次实际请求（包括重试）之前都检查。
            read_limit = self.stats.get("timeouts", {}).get("read")
            summary = "正在请求本次决策"
            if read_limit is not None:
                summary += f"（读取等待上限 {read_limit:g} 秒）"
            self.events.emit(role.name, "model_request", "started", summary=summary)
            self.stats["calls"] += 1
            reply = None
            begin = time.perf_counter()
            try:
                reply = self.swarm.get_chat_completion(
                    agent=role, history=messages, context_variables={},
                    model_override=self.name, stream=False, debug=False)
                self.record_usage(reply)
                message = parse(reply)
                self.events.emit(role.name, "model_request", "completed",
                                 ms=(time.perf_counter() - begin) * 1000, summary="模型请求已完成")
                return message
            except ClientDisconnected:
                raise
            except Exception as error:
                detail = diagnostic(reply, role, self.stats["calls"], error)
                if "timeouts" in self.stats:
                    detail["timeouts"] = dict(self.stats["timeouts"])
                self.stats["diagnostics"].append(detail)
                self.events.emit(role.name, "model_request", "failed",
                                 ms=(time.perf_counter() - begin) * 1000, summary=failure_message(detail))
                if allow_retry and isinstance(error, ResponseError) and error.retry and attempt == 0:
                    messages = messages + [{"role": "user", "content":
                        "上次响应不完整且未执行。请缩短输出，返回完整的工具参数或简短回答。"}]
                    continue
                raise ModelRequestError(detail) from None

    def record_usage(self, reply):
        """统计包括重试在内的实际返回用量。"""
        if reply.usage:
            self.stats["prompt_tokens"] += reply.usage.prompt_tokens
            self.stats["completion_tokens"] += reply.usage.completion_tokens
        else:
            self.stats["unknown_usage"] += 1

    def decide(self, agent, history, ctx):
        """使用真实观察继续调查，自主选择相对路径、任务号与回答内容。"""
        return self.ask(agent, model_messages.prepare(history, ctx),
                        allow_retry=not (ctx.get("closing") or ctx.get("summarizing")))

    def run(self, root, question):
        """同一个实例将事件出口传入官方 Swarm，并保留中断时的真实用量。"""
        import agent_loop
        try:
            ctx = agent_loop.run(root, question, self.decide, mode="模型工具调用", on_event=self.events)
        except Exception as error:
            if getattr(error, "context", None) is not None:
                error.context["usage"] = self.stats
            raise
        ctx["usage"] = self.stats
        return ctx

    def close(self):
        self.swarm.client.close()


def clean_question(root, question):
    """把当前项目的目录前缀留在本机，拒绝其他绝对路径及疑似凭据。"""
    from pathlib import Path
    directory = str(Path(root).resolve()).replace("\\", "/")
    pattern = re.escape(directory) + r"(?=/|[\s，。！？,;:：]|$)/*"
    text = re.sub(pattern, "当前项目 ", question.replace("\\", "/"), flags=re.I)
    if re.search(r"(?i)[a-z]:/|/home/|/Users/|//", text):
        raise ValueError("问题中包含其他绝对路径。启动时已指定项目，请用项目相对路径提问")
    if re.search(r"(?i)sk-|bearer\s|password|api[_-]?key|token\s*[:=]", text):
        raise ValueError("问题中疑似包含凭据，请移除")
    return text


def prepare(root, question, on_event=None, read_timeout=45):
    """联网请求前完成问题和配置校验；这里只构造客户端，不调用模型。"""
    question = clean_question(root, question)
    model = configured(on_event, read_timeout=read_timeout)
    try:
        question = question.replace(model.swarm.client.api_key, "[已隐藏]")
        return model, question
    except Exception:
        model.close()
        raise


def run(root, question, on_event=None, read_timeout=45):
    """显式联网入口；无额外探测调用，失败时不会切换到离线演示。"""
    model, question = prepare(root, question, on_event, read_timeout=read_timeout)
    try:
        return model.run(root, question)
    finally:
        model.close()
