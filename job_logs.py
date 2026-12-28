"""解析 Slurm 调度表和日志，只接受已扫描的项目内路径。"""
import csv
import io
import posixpath
import re
import shlex
from pathlib import Path
from project_files import readable

import scripts


def local_name(name, work):
    """按集群 WorkDir 转换历史路径，只返回安全的项目相对路径。"""
    if name.startswith("/"):
        if not work.startswith("/"):
            return None
        name = posixpath.relpath(name, work)
    return scripts.candidate(name)


def read_text(path):
    """读取最多 4 MiB 日志，超限或解码失败时由调用方记录缺口。"""
    with path.open("rb") as stream:
        data = stream.read(4194305)
    if len(data) > 4194304:
        raise ValueError("日志超过 4 MiB，未解析")
    return data.decode("utf-8-sig")


def read_accounting(text):
    """从 PSV 文本提取任务号和调度字段，保留重复任务的所有行。"""
    rows = {}
    reader = csv.DictReader(io.StringIO(text), delimiter="|")
    if "JobID" not in (reader.fieldnames or []):
        raise ValueError("调度表缺少 JobID")
    for row in reader:
        job_id = row["JobID"]
        if not job_id:
            raise ValueError(f"调度表第 {reader.line_num} 行缺少任务号")
        row["line"] = reader.line_num
        rows.setdefault(job_id, []).append(row)
    return rows


def read_job_log(text, name, job):
    """按行提取关键证据，保留来源；不把普通警告判为异常。"""
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        digest = re.fullmatch(r"([a-fA-F0-9]{64}) [ *](.+)", line)
        if digest:
            path = local_name(digest[2], job["work"])
            if path:
                job["hashes"].setdefault(path, []).append(digest[1].lower())
        elif re.match(r"^\+\s+(\S*/)?python3?\s", line):
            job["commands"].append(line[1:])
        elif re.match(r"^(\w+Error|Exception|KeyboardInterrupt|SystemExit)(:|$)", line):
            job["errors"].append(line)
        elif line.startswith("JOB="):
            if line[4:] != job["id"]:
                job["issues"].append("日志任务号冲突")
                job["mismatch"] = True
        elif line.startswith("END="):
            job["end"] = line[4:]
        elif not line.startswith(("START=", "total=", "Traceback ")):
            continue
        job["evidence"].append({"file": name, "line": number, "text": line})


def read_logs(job, account, paths):
    """按调度路径或同名日志定位文件，歧义和缺失只记录，不猜测。"""
    for suffix, field in [(".out", "StdOut"), (".err", "StdErr")]:
        raw = account.get(field)
        if raw:
            name = local_name(raw, job["work"])
        else:
            name = "00-log/" + job["id"] + suffix
        if name not in paths:
            job["issues"].append(f"{field} 缺失或无法映射 {raw or name}")
            continue
        try:
            checked = paths[name]
            # 调度字段不能把任意源码或敏感文件冒充日志。
            if not readable("Run", Path(name)):
                raise ValueError("日志路径类型不属于 Run")
            read_job_log(read_text(checked), name, job)
        except (OSError, ValueError) as error:
            job["issues"].append(str(error))


def command_paths(job):
    """仅支持单条 python 脚本 输入 输出，返回三个候选路径。"""
    if len(job["commands"]) != 1 or job.get("mismatch"):
        job["issues"].append("命令缺失、多条或任务号不符")
        return {}
    try:
        words = shlex.split(job["commands"][0])
    except ValueError as error:
        job["issues"].append(str(error))
        return {}
    if len(words) != 4 or not words[1].endswith(".py"):
        job["issues"].append("不支持的命令格式")
        return {}
    result = {}
    for role, word in zip(["script", "input", "output"], words[1:]):
        result[role] = local_name(word, job["work"])
        if not result[role]:
            job["issues"].append(f"无法映射 {word}")
    return result


def command_hint(line):
    """只识别日志里的简单调用，不执行命令、不读取被调用文件。"""
    text = re.sub(r"^\s*[$>+]\s*", "", line.strip())
    text = re.sub(r"^PS [^>\r\n]+>\s*", "", text)
    source = re.fullmatch(r"source\s*\((.*?)\)\s*;?\s*(?:#.*)?", text)
    if source:
        literal = re.fullmatch(r"""(?:file\s*=\s*)?(["'])([^"']+)\1\s*(?:,.*)?""", source[1])
        return {"program": "source", "script": scripts.candidate(literal[2]) if literal else None}
    try:
        words = shlex.split(text, comments=True)
    except ValueError:
        return None
    if not words:
        return None
    program = posixpath.basename(words[0]).removesuffix(".exe")
    if program not in {"Rscript", "python", "python3", "bash", "sh", "source"}:
        return None
    if any(symbol in text for symbol in ("&&", "||", ";", "|", ">", "<")):
        return {"program": program, "script": None}
    if program == "Rscript" and "-e" in words:
        position = words.index("-e") + 1
        nested = command_hint(words[position]) if position < len(words) and re.match(r"source\s*\(", words[position]) else None
        return {"program": program, "script": nested["script"] if nested else None}
    arguments = words[1:]
    while arguments and arguments[0] in {"--vanilla", "--no-save", "--no-restore", "-u", "-B"}:
        arguments = arguments[1:]
    name = scripts.candidate(arguments[0]) if arguments and not arguments[0].startswith("-") else None
    return {"program": program, "script": name}


def local_status(record):
    """结束标记或产物本身不证明成功；退出零码与错误同时出现属于冲突。"""
    exits = record["exit_codes"]
    if (0 in exits and (record["errors"] or any(code != 0 for code in exits))):
        return "证据冲突"
    if record.get("ambiguous"):
        return "无法确认"
    if not record["command"]:
        return "无法确认"
    if record["errors"] or any(code != 0 for code in exits):
        return "失败"
    if 0 in exits and record["command"].get("script"):
        return "确认成功"
    return "存在调用记录但未证实成功"


def parse_run_records(text, name):
    """逐次调用分账，适用于项目内历史、终端记录和普通日志的有限格式。"""
    records, current, directory = [], None, None
    context_sources, pending_start = [], None
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if line.startswith("START="):
            pending_start = line[6:][:100]
            context_sources.append({"file": name, "line": number})
            continue
        if line.startswith("CWD="):
            directory = scripts.candidate(line[4:])
            context_sources = [{"file": name, "line": number}]
            continue
        command = command_hint(line)
        if command or current is None:
            if not command and not re.match(r"(?:Error\b|Execution halted|Traceback|\w+Error:|OUTPUT=|INPUT=)", line):
                continue
            current = {"id": f"local:{name}:{number}", "command": command,
                       "location": {"file": name, "line": number},
                       "work": directory, "start": pending_start, "end": None, "names": {},
                       "hashes": {}, "errors": [], "exit_codes": [], "evidence": list(context_sources),
                       "issues": []}
            pending_start = None
            if command:
                current["names"]["script"] = command["script"]
                if not command["script"]:
                    current["issues"].append("调用路径为动态表达式、复合命令或不支持的参数形式")
            records.append(current)
            if len(records) > 200:
                records.pop()
                if records:
                    records[-1]["issues"].append("调用记录超过 200 条，后续未解析")
                break
        relevant = bool(command)
        if line.startswith("END="):
            current["end"] = line[4:][:100] or f"{name}:{number}"
            relevant = True
        exit_code = re.fullmatch(r"(?:EXIT(?:_CODE)?|ExitCode|exit(?: code| status)?|returncode)\s*[:=]\s*(-?\d+)(?::(\d+))?", line, re.I)
        if exit_code:
            current["exit_codes"].append(int(exit_code[1]) or int(exit_code[2] or 0))
            current["end"] = current["end"] or f"{name}:{number}（退出记录）"
            relevant = True
        if re.match(r"(?:Error\b|Execution halted|Traceback\b|\w+Error:|Exception:)", line) or re.search(r": (?:command not found|No such file or directory)$", line):
            current["errors"].append(line[:400])
            relevant = True
        for marker, role in (("OUTPUT=", "output"), ("INPUT=", "input")):
            if line.startswith(marker):
                path = scripts.candidate(line[len(marker):].strip())
                relevant = True
                if path is not None and any(value == path for key, value in current["names"].items() if key.startswith(role)):
                    continue
                if role in current["names"]:
                    count = sum(key.startswith(role) for key in current["names"])
                    role += str(count + 1)
                current["names"][role] = path
                if path is None:
                    current["issues"].append("产物或输入记录不是可定位的项目内相对路径")
                relevant = True
        digest = re.fullmatch(r"([a-fA-F0-9]{64}) [ *](.+)", line)
        if digest:
            path = scripts.candidate(digest[2])
            if path:
                current["hashes"].setdefault(path, []).append(digest[1].lower())
            relevant = True
        if relevant:
            current["evidence"].append({"file": name, "line": number})
        if line.startswith("END="):
            current = None
    for record in records:
        record["run_status"] = local_status(record)
    return records
