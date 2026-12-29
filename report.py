"""开放式回答和追加式调查记录，引用索引由本地程序生成。"""
import html
import json
import re
import project_files
import lineage
import deliveries
import reading


def file_summary(observation):
    """采用工具计算的总数，明确分页和扫描范围，不让模型猜数量。"""
    data, args = observation["result"]["data"], observation["arguments"]
    label = args.get("extension") or ("代码文件" if args.get("kind") == "code" else "匹配文件")
    qualifier = "共" if data["complete"] and not data.get("skipped") else "已检查范围至少找到"
    lines = [f"{args.get('path', '.')} 范围内，{label} {qualifier} {data['total_matches']} 个。",
             "默认不计入环境、依赖和缓存目录；按扩展名识别代码，不代表已执行。"]
    lines.append("类型统计 " + json.dumps(data["by_extension"], ensure_ascii=False))
    for row in data["matches"]:
        lines.append("- " + row["path"])
    if data["next_offset"] is not None:
        lines.append(f"以上仅本页，继续列出时 offset={data['next_offset']}。")
    if not data["complete"] or data.get("skipped"):
        lines.append("扫描达到上限或有无法读取的项，不能认定为全项目总数。")
    return "\n".join(lines)


def evidence_summary(ctx):
    """预算耗尽或引用错误时，汇总实际观察，不从文件存在推断运行成功。"""
    lines = []
    unknown, success, failed, possible = [], [], [], []
    for obs in ctx["observations"]:
        result = obs["result"]
        if not result["ok"]:
            lines.append(f"- {obs['tool']} 未完成：{result['error']}")
            continue
        data = result["data"]
        source = " ".join("[" + key + "]" for key in result["evidence_ids"][:8])
        if obs["tool"] == "search_files":
            lines.extend([file_summary(obs), "来源 " + source])
        elif obs["tool"] == "read_file":
            rows = data["lines"]
            location = f"{data['path']} 第 {rows[0]['line']}～{rows[-1]['line']} 行" if rows else data["path"]
            lines.append("- 已阅读 " + location + " " + source)
            if data["next_start"]:
                lines.append(f"  后续内容尚未读取，next_start={data['next_start']}。")
            if data["path"].lower().endswith(tuple(project_files.CODE)):
                unknown.append(data["path"])
        elif obs["tool"] == "inspect_job":
            item = f"任务 {data['id']}，{data['files']['script']['path']} {source}"
            if data["run_status"] == "调度成功":
                success.append(item + "（调度记录支持成功）")
            elif data["run_status"] == "失败":
                failed.append(item)
            else:
                unknown.append(item)
        elif obs["tool"] == "inspect_runs":
            for record in data["records"]:
                item = f"{record['id']}：{record['run_status']} {source}"
                if record["run_status"] == "确认成功":
                    success.append(item + "（明确退出零码，无已知冲突）")
                elif record["run_status"] == "失败":
                    failed.append(item)
                elif record["run_status"] == "存在调用记录但未证实成功":
                    possible.append(item)
                else:
                    unknown.append(item)
            lines.extend("- " + issue for issue in data["issues"])
        elif obs["tool"] == "list_directory":
            lines.append(f"- 已浏览 {obs['arguments'].get('path', '.')} 的一页目录 " + source)
        else:
            lines.append(f"- 已取得 {obs['tool']} 的观察，详情见调查记录 " + source)
    if not lines:
        return "本次尚未取得可用的文件观察，无法核实项目内容。"
    lines.extend(["", "代码运行证据", "已确认成功：" + ("；".join(success) or "尚无可核实项"),
                  "可能执行过：" + ("；".join(possible) or "未作推断"),
                  "失败：" + ("；".join(failed) or "尚无可核实项"),
                  "无法确认：" + ("；".join(dict.fromkeys(unknown)) or "其余未调查代码"),
                  "这只是本次已取得的证据范围，不代表全部脚本的实际运行状态。"])
    return "\n".join(lines)


def result_findings(result):
    """从已完成工具的结构化数据提取事实，不从原始日志或文件存在推理。"""
    if not result.get("ok"):
        return []
    data = result.get("data") or {}
    if "run_status" not in data or "id" not in data:
        return []
    lines = [f"任务 {data['id']}：{data['run_status']}。"]
    errors = data.get("record", {}).get("errors", data.get("errors", []))
    if errors:
        lines.append("记录的错误：" + "；".join(errors))
    if "output_status" in data:
        lines.append(f"产物核验：{data['output_status']}；产物存在或摘要一致不能证明运行成功。")
    return lines


def delivery_summary(ctx):
    """按岗位展示已交付结论与引用，避免预算兜底退化成文件操作清单。"""
    lines = []
    for key, role in (("runs", "Run"), ("code", "Code"), ("trace", "Trace")):
        for delivery in ctx.get(key, []):
            ids = [item for item in delivery["evidence_ids"] if item in ctx["evidence"]]
            citations = " ".join(f"[{item}]" for item in ids[:8])
            stale = any(ctx.get("reading", {}).get(row["path"], {}).get("version", row["version"]) != row["version"]
                        for row in delivery.get("coverage", []))
            state = "历史交回（文件已变更，不能作为当前版本结论）" if stale else "已交回"
            if delivery.get("resolved") and not stale:
                state = "历史自动交回（已由补查覆盖）"
            lines.append(f"- {role} {state}：{delivery['summary']} {citations}".rstrip())
            for finding in deliveries.visible(delivery.get("findings", []), 80):
                sources = " ".join(f"[{key}]" for key in finding["evidence_ids"] if key in ctx["evidence"])
                lines.append(f"  {finding['kind']}：{finding['conclusion']} {sources}")
            for record in delivery["records"]:
                findings = result_findings(record)
                if findings:
                    sources = " ".join(f"[{item}]" for item in record["evidence_ids"][:8]
                                       if item in ctx["evidence"])
                    lines.append("  " + " ".join(findings) + " " + sources)
    if not lines:
        return ""
    text = "已取得的岗位结论（仅限已调查范围）\n" + "\n".join(dict.fromkeys(lines))
    for item in re.findall(r"\[(E\d{4,})\]", text):
        if item not in ctx["evidence"]:
            text = text.replace(f"[{item}]", "（引用待核实）")
    return project_files.redact(text)


def code_summary(ctx):
    """直接呈现本地工具提取的声明输出和覆盖状态，不依赖模型成功交付。"""
    lines = []
    for row in ctx.get("reading", {}).values():
        lines.append("- " + reading.describe(row))
        for output in row["outputs"]:
            target = output.get("path") or "未解析表达式：" + (output.get("expression") or "未指定目标")
            sources = " ".join(f"[{key}]" for key in output["evidence_ids"] if key in ctx["evidence"])
            lines.append(f"  声明输出 {target} · 第 {output['line']} 行 · {output.get('function', '')} {sources}")
        if row["inspection_complete"] and not row["outputs"]:
            lines.append("  本地完整扫描未发现受支持的静态输出语句；不排除未支持或间接写出方式。")
    return project_files.redact("\n代码检查范围与声明输出（实际生成情况未核验）\n" + "\n".join(lines)) if lines else ""


def partial_delivery(ctx, role, reason):
    """限额到达时仅交回本次派单的成功观察，通过正常交付函数保存。"""
    records = [obs["result"] for obs in ctx["observations"][ctx["assignment_start"]:]
               if obs["role"] == role and obs["result"]["ok"]]
    ids = list(dict.fromkeys(item for record in records for item in record["evidence_ids"]))[:40]
    findings = [line for record in records for line in result_findings(record)]
    summary = deliveries.summary(ctx, role) or " ".join(dict.fromkeys(findings)) or f"已取得 {len(records)} 次工具观察，尚未形成完整结论"
    if role == "Code":
        coverage = "\n".join(reading.describe(row) for row in reading.current(ctx))
        summary = coverage + "\n" + summary if coverage else summary
    return {"summary": project_files.redact(summary)[:1800], "evidence_ids": ids,
            "gaps": [reason + "；本次为部分交付，未核验部分不能视为完成"]}


def check_summary(ctx):
    """简短呈现程序核验的清单；没有支持的核验器就明确未核验。"""
    lines = []
    for item in ctx.get("checks", []):
        ids = [key for key in item["evidence_ids"] if key in ctx["evidence"]]
        verified = item["status"] in {"已核实", "已分析"} and bool(ids)
        answer = item["answer"] if verified else ("未提供自动核验器，不能据此判定回答无效" if item["kind"] == "other" else "尚无匹配的结构化核验结果")
        sources = " ".join(f"[{key}]" for key in ids)
        lines.append(f"- {item['question']}：{item['status'] if verified else '未核验'}；{answer} {sources}".rstrip())
    return project_files.redact("原问题核验清单\n" + "\n".join(lines)) if lines else ""


def complete_answer(ctx, text=""):
    """直接回答、工具统计和证据兜底共用入口，不按用户问法分类。"""
    observations = ctx["observations"]
    searches = [obs for obs in observations if obs["tool"] == "search_files" and obs["result"]["ok"]]
    inventory = observations and all(obs["tool"] in ("search_files", "list_directory") for obs in observations)
    if not text.strip():
        checks = check_summary(ctx)
        if checks:
            gaps = list(dict.fromkeys(ctx.get("gaps", [])))
            return checks + code_summary(ctx) + ("\n缺口：" + "；".join(gaps) if gaps else "")
        delivered = delivery_summary(ctx)
        if delivered:
            gaps = list(dict.fromkeys(ctx.get("gaps", [])))
            return delivered + code_summary(ctx) + ("\n缺口：" + "；".join(gaps) if gaps else "")
        if inventory:
            listing = "\n\n".join(file_summary(obs) for obs in searches)
            return listing + "\n仅有文件清单，不能确认执行顺序，缺少运行记录。"
        fallback = evidence_summary(ctx)
        if ctx.get("gaps"):
            fallback += "\n缺口：" + "；".join(ctx["gaps"])
        return fallback + code_summary(ctx)
    invalid = re.findall(r"\[(E\d{4,})\]", text)
    invalid = [key for key in invalid if key not in ctx["evidence"]]
    if invalid:
        for key in invalid:
            text = text.replace("[" + key + "]", "（引用待核实）")
        return ("以下为待核实的模型说明，部分引用错误，运行与科研判断尚不能确认。\n\n"
                + text + "\n\n已取得的证据\n" + evidence_summary(ctx))
    if not re.search(r"\[E\d{4,}\]", text):
        text += "\n\n来源位置见下方证据索引；运行历史、数据来源和科研解释仍需结合这些资料核实。"
    if ctx.get("checks"):
        text += "\n\n" + check_summary(ctx)
    text += code_summary(ctx)
    return text


def order_sections(ctx):
    """分别呈现设计关系和调用证据；不从文件名、时间戳排列全项目。"""
    tasks, dependencies = lineage.delivered_records(ctx)
    lines = ["", "## 代码设计上的依赖顺序", "",
             "以下为静态调用或数据依赖候选，可能是分支或部分关系，不证明实际执行。"]
    relations = lineage.design_relations(dependencies)
    for relation in relations:
        via = "，经 " + relation["via"] if relation.get("via") else ""
        uncertain = "；控制流不确定" if relation["uncertain"] else ""
        lines.append(f"- {relation['from']} → {relation['to']}（{relation['relation']}{via}，"
                     f"{relation['to'] if relation.get('via') else relation['from']} 第 {relation['line']} 行{uncertain}）")
    if not relations:
        lines.append("- 尚无可拼接的脚本间依赖；不能按文件名或修改时间强排。")
    for item in dependencies:
        if item.get("type") == "files" and not item.get("path"):
            lines.append(f"- {item.get('source_script')} 第 {item['line']} 行路径未解析：{item.get('expression', '')}")
    lines.extend(["", "## 有记录支持的实际执行顺序", "",
                  "逐项列出执行台账；不同文件之间不推定先后。同一日志内只保留调用出现顺序，不代表成功或完成顺序。"])
    if not tasks:
        lines.append("- 无可核实的运行台账，实际执行顺序无法确认；没有 Slurm 不影响代码调查。")
    for task in tasks:
        script = task["files"]["script"]
        sources = "；".join(f"{row['file']}:{row['line']}" for row in task["evidence"][:12])
        lines.append(f"- {task['id']} · {script['path'] or '脚本未知'} · {task['run_status']}；"
                     f"当前脚本版本：{script['status']}；证据：{sources or '缺失'}")
        for error in task.get("errors", []):
            lines.append("- 错误：" + error)
        for issue in task["issues"]:
            lines.append("- 缺证：" + issue)
    lines.append("历史版本的成功不代表当前脚本一致；产物存在、行数、final 名称或空 err 均不能单独证明成功。")
    return lines


def render(ctx):
    """展示回答与实际观察；证据不足时也生成可读的部分报告。"""
    lines = ["# ProjectTrace 调查报告", "", ctx["question"], "",
             ctx["mode"] + " · " + ctx["stop"], ""]
    lines.append(ctx.get("answer") or complete_answer(ctx))
    if ctx.get("code") or ctx.get("runs"):
        lines.extend(order_sections(ctx))
    lines.extend(["", "## 调查记录", ""])
    for number, observation in enumerate(ctx.get("observations", []), 1):
        result = observation["result"]
        lines.append(f"### {number}. {observation['role']} · {observation['tool']}")
        lines.append("参数 " + json.dumps(observation["arguments"], ensure_ascii=False))
        if result["ok"]:
            lines.append("依据 " + "、".join(result["evidence_ids"]))
            lines.append(json.dumps(result["data"], ensure_ascii=False, indent=2))
        else:
            lines.append("失败 " + result["error"])
    lines.extend(["", "## 调查边界", "",
                  "编号检查只确认来源已登记，不自动证明模型结论在科学和语义上成立。",
                  "搜索和阅读存在上限，源码中的命令不等于已执行，不自动重跑科研脚本。"])
    for issue in ctx.get("gaps", []) + ctx.get("conflicts", []):
        lines.append("- " + issue)
    lines.extend(["", "## 证据索引", ""])
    for key, source in ctx["evidence"].items():
        location = source.get("file", "projecttrace.db")
        if "line" in source:
            location += f" 第 {source['line']} 行"
        if "snapshot" in source:
            location += f" 快照 {source['snapshot']}"
        lines.append(f"- {key} {location}")
    return "\n".join(lines)


def markdown(text):
    """外部内容按文本展示，禁用 HTML 与外部图片链接。"""
    return html.escape(text, quote=False).replace("[", "&#91;").replace("]", "&#93;")
