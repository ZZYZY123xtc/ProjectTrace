"""与问法无关的调查状态和最终引用检查。"""
import re
import tools


def start(root, question, mode, steps):
    """初始化共享证据、追加式观察和预算，无离线问题分类。"""
    ctx = tools.new_context(root)
    ctx.update({"question": question, "active_agent": "Explorer", "observations": [],
                "conflicts": [], "gaps": [], "decisions_left": steps,
                "handoffs_left": 4, "returns_left": 1, "mode": mode,
                "answer": "", "stop": "决策次数已达上限"})
    return ctx


def validate_answer(ctx, text):
    """普通回答不强制编号；仅指出显式编号错误，不丢弃整份回答。"""
    if not isinstance(text, str) or not text.strip():
        return "没有最终回答"
    ids = re.findall(r"\[(E\d{4,})\]", text)
    if ids and not tools.verify_citations(ctx, ids):
        return "部分引用编号未登记"
    return ""
