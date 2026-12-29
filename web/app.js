"use strict";
const $ = id => document.getElementById(id);
let rows = [], current, answer, controller, running = false, online = false;
let switching = false, projectVersion = null, projectEpoch = 0;
let projectSelected = false;
const roleNodes = new Map();
function add(parent, tag, text, style = "") {
  const element = document.createElement(tag);
  element.textContent = text;
  element.className = style;
  parent.append(element);
  return element;
}
async function post(path, data) {
  const response = await fetch(path, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(data)});
  const value = await response.json();
  if (!response.ok) throw Error(value.error || "请求已拒绝");
  return value;
}
function notice(error) {
  $("notice").textContent = error instanceof TypeError && /fetch/i.test(error.message)
    ? "无法连接本地工作台，请启动 ui.py 并保持 PowerShell 运行。" : error.message || error;
}
function pick(text) { $("q").value = text; $("q").focus(); }
function projectControls() {
  $("project-switch").disabled = running || switching || projectVersion === null;
  $("project-path").disabled = running || switching;
  $("run").disabled = running || switching || !online || !projectSelected || projectVersion === null;
}
function clearProjectView() {
  rows = [];
  current = answer = undefined;
  $("q").value = "";
  for (const id of ["progress", "answer", "record", "job-panels"]) $(id).hidden = true;
  $("trail").replaceChildren();
  $("list").replaceChildren();
  $("evidence").replaceChildren();
  for (const id of ["body", "stats", "saved", "completed", "current", "counts"]) $(id).textContent = "";
  $("project-details").open = false;
  $("overview-notice").textContent = "展开时读取，不影响上方提问。";
  draw(undefined);
  resetRoles();
}
function applyProject(data) {
  if (projectVersion !== null && projectVersion !== data.project_version) clearProjectView();
  projectVersion = data.project_version;
  projectSelected = data.project_selected !== false;
  online = data.model;
  $("project").textContent = data.project;
  if (!projectSelected) $("project-picker").open = true;
  projectControls();
}
function resetRoles() {
  roleNodes.clear();
  $("roles").replaceChildren();
  for (const name of ["Manager", "Code", "Run", "Trace"]) {
    const card = add($("roles"), "div", "", "role-card");
    add(card, "strong", name);
    roleNodes.set(name, add(card, "span", "未参与"));
  }
}
function showAnswer(value, interrupted = false) {
  if (!value) return;
  answer = value;
  const ctx = value.record;
  $("answer-title").textContent = interrupted ? "调查中断：已知与缺口" : ctx.stop.includes("未完成") ? "调查结果（未完成）" : "最终回答";
  $("body").textContent = ctx.answer;
  $("stats").textContent = ctx.stop + " · " + ctx.elapsed_ms + " ms · " + (ctx.usage.calls || 0) + " 次模型请求";
  $("evidence").replaceChildren();
  for (const [id, source] of Object.entries(ctx.evidence)) add($("evidence"), "p", id + " · " + JSON.stringify(source));
  for (const gap of [...ctx.gaps, ...ctx.conflicts]) add($("evidence"), "p", gap, "bad");
  $("saved").textContent = "本地报告：" + value.name + ".json / .md";
  $("answer").hidden = false;
}
function receiver() {
  let completed = 0;
  return event => {
    const role = roleNodes.get(event.role);
    if (event.action === "decision" && event.status === "started") {
      if (role) role.textContent = "正在调查";
      $("current").textContent = event.role + " · 正在决定下一步";
    } else if (event.action === "tool") {
      if (event.status === "started") {
        if (role) role.textContent = "正在调用工具";
        $("current").textContent = event.role + " · " + event.summary;
      } else if (event.status === "completed") {
        completed++;
        if (role) role.textContent = "工具已完成";
        $("current").textContent = event.role + " · 本次工具调用已完成";
      }
      else if (role) role.textContent = "调用未完成";
    } else if (event.action === "handoff") {
      if (role) role.textContent = (event.target === "Manager"
        ? event.delivery_status === "partial" ? "已交回（部分成果） → " : "已交回 → "
        : "已派单 → ") + event.target;
      const target = roleNodes.get(event.target);
      if (target) target.textContent = "已接单";
      $("current").textContent = event.role + " → " + event.target + " · 交接成功";
    } else if (event.action === "result") {
      if (role) role.textContent = "已结束";
      $("current").textContent = event.summary;
      showAnswer(event.result);
    } else if (event.action === "error") {
      if (role) role.textContent = "已中断";
      $("current").textContent = "调查中断，已完成步骤保留";
      notice(event.error);
      showAnswer(event.result, true);
      $("record").open = true;
    }
    $("completed").textContent = "已完成 " + completed + " 次工具调用";
    const labels = {decision: "决策", model_request: "模型请求", tool: "工具", handoff: "交接", budget: "预算", closing: "成果整理", result: "结果", error: "中断"};
    const states = {started: "开始", completed: "完成", failed: "未完成", exhausted: "耗尽"};
    const evidence = event.evidence_ids.length ? " · " + event.evidence_ids.join("、") : "";
    add($("trail"), "li", event.seq + ". " + event.role + " · " + (labels[event.action] || event.action) +
        " · " + (states[event.status] || event.status) + " · " + event.summary + " · " + event.ms + " ms" + evidence);
  };
}
function draw(row){
  current=row;
  const flow=$("flow");
  flow.replaceChildren();
  $("title").textContent=row?"数据血缘 · "+row.id:"数据血缘";
  $("inspect").disabled=!row;
  $("sources").replaceChildren();
  $("summary").textContent="来源证据";
  $("detail").textContent=row?"":"没有匹配任务。仍可搜索文件或比较快照。";
  if(!row) return;
  function node(container,label,path,status){
    const btn=add(container,"button","");
    add(btn,"label",label);
    add(btn,"span",path?.split("/").pop() || "未知");
    btn.onclick=()=>{
      flow.querySelectorAll("button").forEach(b=>b.classList.toggle("chosen",b===btn));
      $("detail").textContent=label+" · "+(path || "未定位")+"\n"+status;
    };
    return btn;
  }
  const left=add(flow,"div","");
  node(left,"输入",row.input,row.inputStatus || "未知");
  node(left,"脚本",row.script,row.scriptStatus || "未知");
  add(flow,"b","→");
  const center=add(flow,"div","");
  node(center,"Slurm · "+row.status,row.id,row.issues.join(" · ") || row.status);
  add(flow,"b","→");
  const right=add(flow,"div","");
  const title=row.status==="调度成功" && row.outputStatus==="一致" && !row.issues.includes("缺 END")?"已核验输出":"输出候选";
  node(right,title,row.output,row.outputStatus || "未知").click();
  for(const ref of row.refs) node(right,"报告引用",ref,"与历史输出摘要一致");
  $("summary").textContent="来源证据 · "+row.evidence.length+" 条";
  for(const loc of row.evidence) add($("sources"),"div",loc);
  for(const issue of row.issues) add($("sources"),"div",issue,"bad");
}
function list(){
  const visible=rows.filter(r=>$("filter").value==="全部" || r.status===$("filter").value);
  $("counts").textContent=visible.length+" / "+rows.length+" 项任务 · "+rows.filter(r=>r.status==="失败").length+" 项失败";
  $("list").replaceChildren();
  draw(visible.find(r=>r.id===current?.id) || visible.find(r=>r.refs.length) || visible[0]);
  for(const r of visible){
    const btn=add($("list"),"button","",current===r?"active":"");
    add(btn,"strong","#"+r.id);
    add(btn,"span",r.status,"badge "+(r.status==="调度成功"?"good":"bad"));
    add(btn,"em",r.script?.split("/").pop() || "未定位脚本");
    btn.onclick=()=>{
      $("list").querySelectorAll("button").forEach(b=>b.classList.toggle("active",b===btn));
      draw(r);
    };
  }
}
async function refresh() {
  if (switching) return;
  const epoch = projectEpoch;
  $("refresh").disabled = true;
  try {
    const data = await post("/status", {});
    if (epoch !== projectEpoch) return;
    applyProject(data);
    if (!projectSelected) notice("请先在上方填写本机项目文件夹的完整路径，并点击切换目录。");
    else if (!online) notice("模型未启用，请以 --allow-model 启动本地工作台后再提问。");
    else if (!running) notice("联网已显式启用；每次发送前仍需确认项目可共享。配置会在调查开始前检查。");
  } catch (error) { notice(error); }
  finally { $("refresh").disabled = false; }
}
async function loadOverview() {
  if (!projectSelected) {
    $("overview-notice").textContent = "请先选择项目目录。";
    return;
  }
  const version = projectVersion;
  $("job-panels").hidden = true;
  try {
    const data = await post("/overview", {project_version: version});
    if (version !== projectVersion) return;
    rows = data.jobs;
    $("job-panels").hidden = !rows.length;
    $("overview-notice").textContent = rows.length ? data.issues.join(" · ") : "没有可展示的 Slurm 任务，上方仍可调查代码和普通运行记录。";
    if (rows.length) list();
  } catch (error) {
    if (version === projectVersion) $("overview-notice").textContent = "可选详情读取失败，不影响上方提问：" + error.message;
  }
}
$("project-form").onsubmit = async event => {
  event.preventDefault();
  if (running || switching || projectVersion === null) return;
  switching = true;
  projectEpoch++;
  projectControls();
  try {
    const data = await post("/project", {path: $("project-path").value.trim(), confirmed: true,
      project_version: projectVersion});
    applyProject(data);
    $("project-path").value = "";
    notice("已切换到项目“" + data.project + "”。尚未扫描或发送文件，请输入新问题。");
  } catch (error) { notice(error); }
  finally { switching = false; projectControls(); }
};
$("ask-form").onsubmit = async event => {
  event.preventDefault();
  if (running || switching || !projectSelected || projectVersion === null) return;
  if (!confirm("当前项目：“" + $("project").textContent + "”。模型将接收必要的相对路径、脱敏片段和工具观察，可能产生费用。基础脱敏不能保证移除所有敏感内容。确认此项目可发送并继续？")) return;
  running = true;
  projectControls();
  controller = new AbortController();
  $("run").disabled = true;
  $("cancel").disabled = false;
  $("answer").hidden = true;
  $("progress").hidden = false;
  $("record").hidden = false;
  $("trail").replaceChildren();
  $("completed").textContent = "等待调查事件";
  $("current").textContent = "已提交问题，等待服务端事件";
  resetRoles();
  answer = undefined;
  notice("");
  try {
    const response = await fetch("/ask/stream", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({question: $("q").value, confirmed: true, project_version: projectVersion}), signal: controller.signal});
    if (!response.ok) {
      const value = await response.json();
      throw Error(value.error || "调查请求已拒绝");
    }
    await ProjectTraceStream.readEvents(response, receiver());
  } catch (error) {
    $("current").textContent = "调查未完成，已收到的步骤保留";
    $("record").open = true;
    for (const node of roleNodes.values()) if (node.textContent.startsWith("正在")) node.textContent = "已中断";
    notice(error.name === "AbortError" ? "已停止接收，已完成步骤保留；服务端将停止后续模型请求。" : error);
  } finally {
    running = false;
    controller = undefined;
    projectControls();
    $("cancel").disabled = true;
  }
};
function download(extension) {
  if (!answer) return;
  const data = extension === "md" ? answer.markdown : JSON.stringify(answer.record, null, 2);
  const link = document.createElement("a");
  link.href = URL.createObjectURL(new Blob([data], {type: "text/plain;charset=utf-8"}));
  link.download = answer.name + "." + extension;
  link.click();
  // 仅延迟释放下载 URL，不用于生成调查活动或进度。
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}
$("cancel").onclick = () => controller?.abort();
$("filter").onchange = list;
$("refresh").onclick = refresh;
$("project-details").ontoggle = () => { if ($("project-details").open) loadOverview(); };
$("inspect").onclick = () => pick("任务 " + current.id + " 的运行状态如何？");
$("md").onclick = () => download("md");
$("json").onclick = () => download("json");
resetRoles();
projectControls();
refresh();
