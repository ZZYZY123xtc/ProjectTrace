"""单次调查内的 Code 阅读进度；本地内容摘要用于版本隔离，不发送整份源码。"""
import hashlib
import os

import project_files


def file_version(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def plan(ctx, name, args):
    """只在已有权限检查后调用；整文件任务默认从首个未读位置继续。"""
    field = "script" if name == "inspect_script" else "path"
    requested = args[field]
    key = next((key for key in ctx.get("reading", {}) if os.path.normcase(key) == os.path.normcase(requested)), requested)
    version = file_version(project_files.safe_path(ctx["root"], key))
    previous = ctx.get("reading", {}).get(key)
    clean = args.copy()
    clean[field] = key
    task = ctx["task"][-1] if ctx["task"] else {}
    if (name == "read_file" and task.get("read_mode", "whole") == "whole"
            and clean.get("resume", True) and clean.get("start", 1) == 1
            and previous and previous["version"] == version and not previous["complete"]):
        clean["start"] = previous["next_start"]
    return key, version, clean


def merge_ranges(ranges):
    merged = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def update(ctx, name, key, version, data, evidence_ids):
    progress = ctx.setdefault("reading", {})
    old = progress.get(key)
    if not old or old["version"] != version:
        for item in ctx.get("findings", []):
            if item["role"] == "Code" and any(ctx["evidence"].get(eid, {}).get("file") == key
                                               for eid in item["evidence_ids"]):
                item["stale"] = True
        old = {"path": key, "version": version, "ranges": [], "total_lines": None,
               "reached_eof": False, "complete": False, "next_start": 1,
               "inspection_complete": False, "outputs": [], "evidence_ids": [], "truncated_lines": []}
    row = {**old, "ranges": [part[:] for part in old["ranges"]]}
    row["assignment"] = len(ctx["task"])
    row["read_mode"] = ctx["task"][-1].get("read_mode", "whole") if ctx["task"] else "whole"
    row["evidence_ids"] = list(dict.fromkeys(old["evidence_ids"] + evidence_ids))
    if name == "inspect_script":
        row.update(total_lines=data["coverage"]["total_lines"], reached_eof=True,
                   inspection_complete=data["coverage"]["complete"], outputs=data.get("outputs", []))
        if data["coverage"]["complete"] and row["total_lines"]:
            row["ranges"].append([1, row["total_lines"]])
            row["truncated_lines"] = []
    else:
        lines = data["lines"]
        if lines:
            row["ranges"].append([lines[0]["line"], lines[-1]["line"]])
            if not row["inspection_complete"]:
                row["truncated_lines"] = sorted(set(row["truncated_lines"]) | {line["line"] for line in lines if line["truncated"]})
        if data["next_start"] is None:
            row.update(reached_eof=True, total_lines=data["total_lines"])
    row["ranges"] = merge_ranges(row["ranges"])
    next_start = 1
    for start, end in row["ranges"]:
        if start > next_start:
            break
        next_start = max(next_start, end + 1)
    missing = []
    cursor = 1
    for start, end in row["ranges"]:
        if start > cursor:
            missing.append([cursor, start - 1])
        cursor = max(cursor, end + 1)
    if row["total_lines"] is None or cursor <= row["total_lines"]:
        missing.append([cursor, row["total_lines"]])
    missing.extend([line, line] for line in row["truncated_lines"])
    row["unread_ranges"] = missing
    row["complete"] = row["total_lines"] is not None and next_start > row["total_lines"] and not row["truncated_lines"]
    if row["truncated_lines"]:
        next_start = min(next_start, row["truncated_lines"][0])
    row["next_start"] = None if row["complete"] else next_start
    progress[key] = row
    data["reading_progress"] = {k: v for k, v in row.items() if k not in {"outputs", "evidence_ids"}}
    return row


def describe(row):
    ranges = "、".join(f"{start}–{end}" for start, end in row["ranges"]) or "无"
    if row["complete"]:
        method = "本地整文件扫描" if row["inspection_complete"] else "分段阅读"
        return f"{row['path']}：{method}已覆盖 {row['total_lines']} 行；仅静态代码，实际生成情况未核验。"
    end = str(row["total_lines"]) if row["total_lines"] is not None else "文件末尾（总行数未知）"
    missing = "、".join(f"{start}–{last if last is not None else '文件末尾'}" for start, last in row["unread_ranges"])
    clipped = "；有行内截断，需 inspect_script 本地完整分析" if row["truncated_lines"] else ""
    mode = "片段任务；" if row["read_mode"] == "fragment" else ""
    return (f"{row['path']}：{mode}已检查行范围 {ranges}；首个未读位置为第 {row['next_start']} 行，"
            f"未读范围 {missing}；未完整覆盖至 {end}，输出清单不能声称完整{clipped}。")


def current(ctx, evidence_ids=()):
    return [row for row in ctx.get("reading", {}).values()
            if row["assignment"] == len(ctx["task"]) or set(evidence_ids).intersection(row["evidence_ids"])]


def public(row):
    """累计引用只在本机使用，避免模型看到超长引用数组的截断标记。"""
    return {key: value for key, value in row.items() if key != "evidence_ids"}
