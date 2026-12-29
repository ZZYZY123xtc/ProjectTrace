// 运行实际 app.js 的切换逻辑；最小 DOM 替身，不启动浏览器或模型。
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = fs.readFileSync(path.join(__dirname, "../web/app.js"), "utf8");

function element() {
  return {textContent: "", value: "", hidden: false, disabled: false, open: false,
    children: [], append(child) { this.children.push(child); },
    replaceChildren() { this.children = []; }, querySelectorAll() { return []; }, focus() {}};
}
async function page(handler) {
  const nodes = new Map(), requests = [];
  const get = id => {
    if (!nodes.has(id)) nodes.set(id, element());
    return nodes.get(id);
  };
  const context = vm.createContext({
    document: {getElementById: get, createElement: element},
    fetch: async (route, options) => {
      const body = JSON.parse(options.body);
      requests.push({route, body});
      const data = handler ? await handler(route, body) : undefined;
      return {ok: true, json: async () => data || {project: "first", model: true, project_version: 1}};
    }, confirm: () => true, setTimeout, URL, Blob,
  });
  vm.runInContext(source, context);
  await new Promise(setImmediate);
  return {context, get, requests};
}

test("切换提交版本并清空旧结果，不扫描详情或请求模型", async () => {
  const p = await page(route => route === "/project"
    ? {project: "second", model: true, project_version: 2} : undefined);
  p.context.showAnswer({name: "old-report", record: {answer: "旧结果", stop: "调查完成",
    elapsed_ms: 1, usage: {}, evidence: {}, gaps: [], conflicts: []}});
  p.get("q").value = "旧问题";
  p.get("project-path").value = "synthetic-folder";
  await p.get("project-form").onsubmit({preventDefault() {}});
  const request = p.requests.find(item => item.route === "/project");
  assert.equal(request.body.project_version, 1);
  assert.equal(request.body.confirmed, true);
  assert.equal(p.get("project").textContent, "second");
  assert.equal(p.get("q").value, "");
  assert.equal(p.get("answer").hidden, true);
  assert.equal(p.get("body").textContent, "");
  assert.equal(p.get("project-path").value, "");
  assert.equal(vm.runInContext("answer", p.context), undefined);
  assert.equal(p.requests.some(item => item.route.startsWith("/ask") || item.route === "/overview"), false);
});

test("调查期间目录入口禁用，提交不会发送切换请求", async () => {
  const p = await page();
  vm.runInContext("running = true; projectControls();", p.context);
  assert.equal(p.get("project-switch").disabled, true);
  assert.equal(p.get("project-path").disabled, true);
  await p.get("project-form").onsubmit({preventDefault() {}});
  assert.equal(p.requests.filter(item => item.route === "/project").length, 0);
});

test("未选目录时展开选择入口并禁止调查，网页选择后恢复", async () => {
  const p = await page(route => route === "/status"
    ? {project: "尚未选择目录", project_selected: false, model: true, project_version: 1}
    : {project: "selected", project_selected: true, model: true, project_version: 2});
  assert.equal(p.get("project-picker").open, true);
  assert.equal(p.get("run").disabled, true);
  assert.equal(p.get("project-switch").disabled, false);
  await p.get("ask-form").onsubmit({preventDefault() {}});
  await p.context.loadOverview();
  assert.equal(p.requests.length, 1);
  p.get("project-path").value = "synthetic-folder";
  await p.get("project-form").onsubmit({preventDefault() {}});
  assert.equal(p.get("project").textContent, "selected");
  assert.equal(p.get("run").disabled, false);
});

test("旧项目详情迟到时不覆盖新目录页面", async () => {
  let finish;
  const p = await page(route => route === "/overview" ? new Promise(resolve => { finish = resolve; }) : undefined);
  const reading = p.context.loadOverview();
  p.context.applyProject({project: "second", model: true, project_version: 2});
  finish({jobs: [{id: "old-job"}], issues: []});
  await reading;
  assert.equal(p.get("project").textContent, "second");
  assert.equal(p.get("job-panels").hidden, true);
  assert.equal(vm.runInContext("rows.length", p.context), 0);
});

test("专业岗交回部分成果时不显示分析完成", async () => {
  const p = await page();
  const receive = p.context.receiver();
  receive({seq: 1, role: "Code", action: "handoff", status: "completed", target: "Manager",
    delivery_status: "partial", evidence_ids: [], ms: 0, summary: "交回部分成果"});
  const text = vm.runInContext("roleNodes.get('Code').textContent", p.context);
  assert.equal(text, "已交回（部分成果） → Manager");
  assert.equal(text.includes("分析完成"), false);
});
