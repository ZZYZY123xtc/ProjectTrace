"""解析 Slurm 调度表和日志，只接受已扫描的项目内路径。"""
import csv
import io
import posixpath
import re
import shlex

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
            read_job_log(read_text(paths[name]), name, job)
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
