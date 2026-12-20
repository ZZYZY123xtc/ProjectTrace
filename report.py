"""开放式回答和追加式调查记录，引用索引由本地程序生成。"""
import html
import json
import re
import project_files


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


def complete_answer(ctx, text=""):
    """直接回答、工具统计和证据兜底共用入口，不按用户问法分类。"""
    observations = ctx["observations"]
    searches = [obs for obs in observations if obs["tool"] == "search_files" and obs["result"]["ok"]]
    inventory = observations and all(obs["tool"] in ("search_files", "list_directory") for obs in observations)
    if inventory and searches:
        return "\n\n".join(file_summary(obs) for obs in searches)
    if not text.strip():
        return evidence_summary(ctx)
    invalid = re.findall(r"\[(E\d{4,})\]", text)
    invalid = [key for key in invalid if key not in ctx["evidence"]]
    if invalid:
        for key in invalid:
            text = text.replace("[" + key + "]", "（引用待核实）")
        return ("以下为待核实的模型说明，部分引用错误，运行与科研判断尚不能确认。\n\n"
                + text + "\n\n已取得的证据\n" + evidence_summary(ctx))
    if not re.search(r"\[E\d{4,}\]", text):
        text += "\n\n来源位置见下方证据索引；运行历史、数据来源和科研解释仍需结合这些资料核实。"
    return text


def render(ctx):
    """展示回答与实际观察；证据不足时也生成可读的部分报告。"""
    lines = ["# ProjectTrace 调查报告", "", ctx["question"], "",
             ctx["mode"] + " · " + ctx["stop"], ""]
    lines.append(ctx.get("answer") or complete_answer(ctx))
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
