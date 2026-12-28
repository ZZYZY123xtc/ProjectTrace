const test = require("node:test");
const assert = require("node:assert/strict");
const {readEvents} = require("../web/stream.js");

function event(seq, action = "tool") {
  return {seq, role: "Manager", action, status: "completed", summary: "中文片段与证据"};
}
function response(chunks) {
  return {body: new ReadableStream({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(chunk);
      controller.close();
    }
  })};
}
const bytes = text => new TextEncoder().encode(text);

test("跨字节 UTF-8、半行和一次到达多行", async () => {
  const text = [event(1), event(2), event(3, "result")].map(e => JSON.stringify(e)).join("\n") + "\n";
  const seen = [];
  await readEvents(response([...bytes(text)].map(byte => Uint8Array.of(byte))), e => seen.push(e));
  assert.equal(seen.length, 3);
  assert.equal(seen[0].summary, "中文片段与证据");
  const together = [];
  await readEvents(response([bytes(text)]), e => together.push(e.seq));
  assert.deepEqual(together, [1, 2, 3]);
});

test("重复事件只交付一次", async () => {
  const text = [event(1), event(1), event(2, "result")].map(e => JSON.stringify(e)).join("\n") + "\n";
  const seen = [];
  await readEvents(response([bytes(text)]), e => seen.push(e.seq));
  assert.deepEqual(seen, [1, 2]);
});

test("异常中断保留先前事件", async () => {
  const seen = [];
  const text = JSON.stringify(event(1)) + "\n" + '{"seq":2';
  await assert.rejects(readEvents(response([bytes(text)]), e => seen.push(e.seq)), /不完整|格式错误/);
  assert.deepEqual(seen, [1]);
});

test("缺少终止事件不能假装完成", async () => {
  const seen = [];
  await assert.rejects(readEvents(response([bytes(JSON.stringify(event(1)) + "\n")]), e => seen.push(e.seq)), /未收到调查结果/);
  assert.deepEqual(seen, [1]);
});

test("错误终止事件完整交付并停止", async () => {
  const seen = [];
  const text = [event(1), event(2, "error"), event(3)].map(e => JSON.stringify(e)).join("\n") + "\n";
  await readEvents(response([bytes(text)]), e => seen.push(e.seq));
  assert.deepEqual(seen, [1, 2]);
});

test("没有末尾换行的完整终止事件可读取", async () => {
  const seen = [];
  await readEvents(response([bytes(JSON.stringify(event(1, "result")))]), e => seen.push(e.seq));
  assert.deepEqual(seen, [1]);
});

test("无效 UTF-8 不替换成损坏的正文", async () => {
  await assert.rejects(readEvents(response([Uint8Array.of(0xff)]), () => {}));
});

test("底层连接读取失败也保留已到达事件", async () => {
  const seen = [];
  let reads = 0, cancelled = false;
  const source = {body: {getReader() { return {
    async read() {
      if (reads++ === 0) return {done: false, value: bytes(JSON.stringify(event(1)) + "\n")};
      throw Error("connection reset");
    },
    async cancel() { cancelled = true; },
    releaseLock() {}
  }; }}};
  await assert.rejects(readEvents(source, e => seen.push(e.seq)), /connection reset/);
  assert.deepEqual(seen, [1]);
  assert.equal(cancelled, true);
});
