"""单次调查的事件出口；回调只存在实例中，不进入调查上下文或报告。"""


class ClientDisconnected(ConnectionError):
    """客户端已断开，停止后续工具和模型请求。"""


class Events:
    """每次调查独立编号，终止事件只发送一次。"""

    def __init__(self, on_event=None):
        self.on_event = on_event
        self.sequence = 0
        self.finished = False
        self.records = []

    def emit(self, role, action, status, tool="", target="", ms=0,
             evidence_ids=(), summary="", **payload):
        if self.finished:
            return
        self.sequence += 1
        event = {"seq": self.sequence, "role": role, "action": action, "tool": tool,
                 "status": status, "target": target, "ms": round(ms, 2),
                 "evidence_ids": list(evidence_ids), "summary": summary[:180], **payload}
        if self.on_event:
            self.on_event(event)
        self.records.append({key: value for key, value in event.items() if key not in {"result", "error"}})
        if action in {"result", "error"}:
            self.finished = True


def event_sink(on_event=None):
    """模型和 Swarm 复用同一实例；不同调查绝不共享实例。"""
    return on_event if isinstance(on_event, Events) else Events(on_event)
