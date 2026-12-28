"use strict";
(function () {
  async function readEvents(response, onEvent) {
    if (!response.body) throw Error("当前浏览器无法读取流式响应");
    const reader = response.body.getReader();
    const decoder = new TextDecoder("utf-8", {fatal: true});
    let pending = "", lastSeq = 0, terminal = false;
    async function line(text) {
      if (!text.trim()) return;
      let event;
      try { event = JSON.parse(text); }
      catch { throw Error("调查事件不完整或格式错误"); }
      if (!event || !Number.isSafeInteger(event.seq) || event.seq < 1 ||
          typeof event.action !== "string" || typeof event.role !== "string") {
        throw Error("调查事件缺少必要字段");
      }
      if (event.seq <= lastSeq) return;
      lastSeq = event.seq;
      terminal = event.action === "result" || event.action === "error";
      await onEvent(event);
    }
    try {
      while (!terminal) {
        const {value, done} = await reader.read();
        pending += done ? decoder.decode() : decoder.decode(value, {stream: true});
        if (pending.length > 8 * 1024 * 1024) throw Error("单条调查事件过大");
        let boundary;
        while (!terminal && (boundary = pending.indexOf("\n")) >= 0) {
          const text = pending.slice(0, boundary);
          pending = pending.slice(boundary + 1);
          await line(text);
        }
        if (done) {
          if (!terminal && pending.trim()) await line(pending);
          if (!terminal) throw Error("连接意外中断，未收到调查结果；已完成步骤仍保留");
          break;
        }
      }
    } finally {
      try { await reader.cancel(); } catch {}
      reader.releaseLock();
    }
  }
  if (typeof module !== "undefined" && module.exports) module.exports = {readEvents};
  else globalThis.ProjectTraceStream = {readEvents};
})();
