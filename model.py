"""显式启用的模型调查，保留脱敏的工具观察和跨角色消息。"""
import json
import re
from urllib.parse import urlsplit

import httpx
from openai import OpenAI
from swarm import Swarm
import agents
import model_messages
from settings import read_settings


def configured():
    """读取模型配置，仅为指定的学校 HTTP 接口保留特例。"""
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
    client = OpenAI(base_url=url, api_key=key, max_retries=0, timeout=45,
                    http_client=httpx.Client(trust_env=trust_env, follow_redirects=False, timeout=45))
    return Model(client, model)


class ResponseError(ValueError):
    """响应不完整时允许一次重试，其余异常明确报告。"""

    def __init__(self, message, retry=False):
        super().__init__(message)
        self.retry = retry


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


def diagnostic(reply, role, number):
    """仅记录响应元数据，不记录密钥、请求正文或工具参数。"""
    choice = reply.choices[0] if reply and reply.choices else None
    calls = choice.message.tool_calls or [] if choice else []
    known = {function.__name__ for function in role.functions}
    names = [call.function.name if call.function.name in known else "<未知工具>" for call in calls]
    finish = choice.finish_reason if choice else None
    if finish not in (None, "stop", "tool_calls", "length", "content_filter", "function_call"):
        finish = "<未知原因>"
    return {"finish_reason": finish, "tool_call_count": len(calls), "tool_names": names,
            "agent": role.name, "request": number}


class Model:
    """每次调查独立持有 SDK 连接和用量计数，复用官方 Swarm 工具定义。"""

    def __init__(self, client, name):
        self.swarm = Swarm(client=client)
        self.name = name
        self.stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                      "unknown_usage": 0, "diagnostics": []}

    def ask(self, role, messages):
        """只提交指定角色和脱敏消息，统计请求及接口实际返回的 Token。"""
        for attempt in range(2):
            self.stats["calls"] += 1
            reply = None
            try:
                reply = self.swarm.get_chat_completion(
                    agent=role, history=messages, context_variables={},
                    model_override=self.name, stream=False, debug=False)
                self.record_usage(reply)
                return parse(reply)
            except Exception as error:
                detail = diagnostic(reply, role, self.stats["calls"])
                self.stats["diagnostics"].append(detail)
                if isinstance(error, ResponseError) and error.retry and attempt == 0:
                    messages = messages + [{"role": "user", "content":
                        "上次响应不完整且未执行。请缩短输出，返回完整的工具参数或简短回答。"}]
                    continue
                label = str(error) if isinstance(error, ResponseError) else type(error).__name__
                raise RuntimeError(f"模型响应失败（{label}）；{json.dumps(detail, ensure_ascii=False)}") from None

    def record_usage(self, reply):
        """统计包括重试在内的实际返回用量。"""
        if reply.usage:
            self.stats["prompt_tokens"] += reply.usage.prompt_tokens
            self.stats["completion_tokens"] += reply.usage.completion_tokens
        else:
            self.stats["unknown_usage"] += 1

    def probe(self):
        """先要求发起无数据的工具调用，只检查格式，不执行。"""
        message = self.ask(agents.explorer_agent, [{"role": "user",
            "content": "兼容测试。仅调用 search_files，name 为 probe.txt"}])
        calls = message.tool_calls or []
        if len(calls) != 1:
            raise RuntimeError("模型未通过 tools 兼容测试，未发送调查问题")
        function = calls[0].function
        if (function.name, json.loads(function.arguments)) != ("search_files", {"name": "probe.txt"}):
            raise RuntimeError("模型未通过 tools 兼容测试，未发送调查问题")

    def decide(self, agent, history, ctx):
        """使用真实观察继续调查，自主选择相对路径、任务号与回答内容。"""
        return self.ask(agent, model_messages.prepare(history, ctx))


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


def run(root, question):
    """显式联网入口。失败时不切换到离线模拟。"""
    import agent_loop
    model = configured()
    try:
        question = question.replace(model.swarm.client.api_key, "[已隐藏]")
        question = clean_question(root, question)
        model.probe()
        ctx = agent_loop.run(root, question, model.decide, mode="模型工具调用")
        ctx["usage"] = model.stats
        return ctx
    finally:
        model.swarm.client.close()
