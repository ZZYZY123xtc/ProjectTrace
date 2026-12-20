"use strict";
const $ = id => document.getElementById(id);
let rows = [], current, answer;
function add(parent,tag,text,style=""){
  const el=document.createElement(tag);
  el.textContent=text;
  el.className=style;
  parent.append(el);
  return el;
}
async function post(path,data){
  const response=await fetch(path,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(data)});
  const value=await response.json();
  if(!response.ok) throw Error(value.error || "请求已拒绝");
  return value;
}
function notice(error){
  $("notice").textContent=error instanceof TypeError && /fetch/i.test(error.message)
    ?"无法连接本地工作台。请在 PowerShell 重新启动 ui.py，保持窗口运行后刷新页面。"
    :error.message || error;
}
function pick(text){$("q").value=text; $("q").focus();}
function presets(){
  $("presets").replaceChildren();
  const failed=rows.find(r=>r.status==="失败");
  const script=rows.find(r=>r.refs.length)?.script || current?.script;
  const examples=[["周报溯源","周报里的筛选结果来自哪次任务？"],["比较快照","最近两次快照有什么变化？"]];
  if(failed) examples.push(["失败原因","任务"+failed.id+"为什么失败？"]);
  if(script) examples.push(["影响预览","修改 "+script+" 有什么影响？"]);
  for(const [label,text] of examples) add($("presets"),"button",label).onclick=()=>pick(text);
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
async function refresh(){
  $("refresh").disabled=true;
  notice("正在核验项目文件…");
  try{
    const data=await post("/overview",{});
    rows=data.jobs;
    $("project").textContent=data.project;
    if(data.model && $("mode").options.length===1) $("mode").add(new Option("联网模型","model"));
    list(); presets(); notice(data.issues.join(" · "));
  } catch(error){notice(error);}
  finally{$("refresh").disabled=false;}
}
document.querySelector("form").onsubmit=async event=>{
  event.preventDefault();
  const mode=$("mode").value, question=$("q").value;
  if(mode==="model" && !confirm("模型会读取必要的项目相对路径、脱敏文本片段和工具观察，可能产生费用。确认该项目可发送这些资料并继续？")) return;
  $("run").disabled=true; $("answer").hidden=true;
  notice("正在调查，请稍候…");
  try{
    answer=await post("/ask",{question,mode});
    const ctx=answer.record;
    $("trail").replaceChildren();
    for(const step of ctx.history){
      add($("trail"),"span",step.role+" · "+(step.tool || (step.target?"→ "+step.target:"结束")));
    }
    $("stats").textContent=ctx.mode+" · "+ctx.elapsed_ms+" ms · "+ctx.usage.calls+" 次模型请求 · "+Object.keys(ctx.evidence).length+" 条证据";
    $("body").textContent=answer.markdown;
    $("body").scrollTop=0;
    $("answer").hidden=false; notice("");
  } catch(error){notice(error);}
  finally{$("run").disabled=false;}
};
function download(ext){
  const data=ext==="md"?answer.markdown:JSON.stringify(answer.record,null,2);
  const a=document.createElement("a");
  a.href=URL.createObjectURL(new Blob([data],{type:"text/plain;charset=utf-8"}));
  a.download=answer.name+"."+ext;
  a.click(); setTimeout(()=>URL.revokeObjectURL(a.href),1000);
}
$("filter").onchange=list;
$("refresh").onclick=refresh;
$("inspect").onclick=()=>pick("任务"+current.id+"的运行状态如何？");
$("close").onclick=()=>$("answer").hidden=true;
$("md").onclick=()=>download("md");
$("json").onclick=()=>download("json");
refresh();
