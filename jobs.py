"""Step 05 只读核实调度状态、历史摘要和当前文件。"""
import argparse
import csv
import json
import posixpath
import re
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import job_logs
import scanner
import versions
import project_files
from project_files import safe_path

ACCOUNT = "00-log/sacct.psv"


def run_status(account, job):
    """综合调度和异常证据，返回历史运行状态。"""
    state = (account.get("State") or "").split("+")[0]
    code = account.get("ExitCode") or ""
    nonzero = re.fullmatch(r"\d+:\d+", code) and code != "0:0"
    failed = state in ("FAILED", "TIMEOUT", "CANCELLED", "OUT_OF_MEMORY", "NODE_FAIL")
    if job.get("mismatch") or (state == "COMPLETED" and (nonzero or job["errors"])):
        return "冲突"
    if failed or nonzero or job["errors"]:
        return "失败"
    if state == "COMPLETED" and code == "0:0":
        return "调度成功"
    return "未知"


def verify(name, job, paths, limit):
    """按完整路径比对当前文件和日志摘要，返回可追溯的核验记录。"""
    hashes = set(job["hashes"].get(name, []))
    item = {"path": name, "historical": None, "current": None, "status": "未知"}
    if len(hashes) == 1:
        item["historical"] = hashes.pop()
    if not name:
        return item
    if any(part.startswith(".") for part in Path(name).parts) or Path(name).suffix.lower() in {".pem", ".key"}:
        item["status"] = "拒绝敏感文件核验"
        return item
    if name not in paths:
        item["status"] = "文件缺失"
    elif len(hashes) > 1:
        item["status"] = "摘要冲突"
    elif not item["historical"]:
        item["status"] = "存在，缺历史摘要"
    else:
        digest, reason = versions.file_hash(paths[name], limit)
        item["current"] = digest
        item["status"] = reason
        if digest:
            item["status"] = "一致" if digest == item["historical"] else "已变化"
    return item


def inspect_job(job_id, rows, paths, limit):
    """合并单个任务的调度行与日志，分别报告运行、版本和产物。"""
    account = rows[0] if len(rows) == 1 else {}
    job = {"id": job_id, "account": rows, "work": account.get("WorkDir") or "",
           "commands": [], "errors": [], "issues": [], "evidence": [],
           "hashes": {}, "end": None, "files": {}}
    for row in rows:
        job["evidence"].append({"file": ACCOUNT, "line": row["line"]})
    if not account:
        job["issues"].append("调度记录缺失或重复")
    job_logs.read_logs(job, account, paths)
    job["run_status"] = run_status(account, job) if len(rows) < 2 else "冲突"
    if not job["end"]:
        job["issues"].append("缺 END")
    names = job_logs.command_paths(job)
    for role in ("script", "input", "output"):
        job["files"][role] = verify(names.get(role), job, paths, limit)
    job["version_status"] = job["files"]["script"]["status"]
    job["output_status"] = job["files"]["output"]["status"]
    return job


def list_jobs(root, limit=100 * 1024 * 1024):
    """扫描项目建立安全路径索引，按任务号合并调度表和孤立日志。"""
    root = Path(root).resolve(strict=True)
    paths = {}
    ids = set()
    for row in scanner.collect(root):
        name = row["相对路径"]
        path = Path(row["绝对路径"])
        try:
            checked = safe_path(root, name)
        except (OSError, ValueError):
            continue
        if checked == path and path.resolve() == path and path.is_relative_to(root):
            paths[name] = path
            if re.fullmatch(r"00-log/[^/]+\.(out|err)", name):
                ids.add(path.stem)
    accounts = {}
    if ACCOUNT in paths:
        accounts = job_logs.read_accounting(job_logs.read_text(paths[ACCOUNT]))
    jobs = []
    for key in sorted(ids | set(accounts)):
        jobs.append(inspect_job(key, accounts.get(key, []), paths, limit))
    return jobs


def list_runs(root, relative="."):
    """只审计选定范围内的运行文本；不依赖 sacct，也不读取源码正文。"""
    root = Path(root).resolve(strict=True)
    paths, status = {}, {}
    selected = safe_path(root, relative)
    entries = [selected] if selected.is_file() else project_files.walk(root, relative, False, status)
    if selected.is_file():
        status["complete"] = True
    for path in entries:
        paths[path.relative_to(root).as_posix()] = path
    groups, issues, checked = {}, [], 0
    complete = status.get("complete", False) and not status.get("skipped")
    for name, path in paths.items():
        if not project_files.readable("Run", Path(name)) or name == ACCOUNT:
            continue
        if checked >= 200:
            complete = False
            issues.append("运行文本达到 200 份上限，请缩小 path")
            break
        checked += 1
        try:
            # 复用有边界和敏感信息检查的读取入口，最大 1 MiB。
            text = "\n".join(project_files.text_lines(root, name))
            records = job_logs.parse_run_records(text, name)
            if any("超过 200 条" in issue for record in records for issue in record["issues"]):
                complete = False
            if path.name.lower() in {"stdout", "stderr", "stdout.txt", "stderr.txt"}:
                key = ("paired", str(Path(name).parent), "stdstreams")
            elif path.suffix.lower() in {".out", ".err", ".stdout", ".stderr"}:
                key = ("paired", str(Path(name).with_suffix("")))
            else:
                key = ("single", name)
            groups.setdefault(key, []).extend(records)
        except (OSError, ValueError) as error:
            complete = False
            issues.append(f"{name} 未解析：{error}")
    result = []
    for key, records in groups.items():
        for record in merge_run_records(records, key[0] == "paired"):
            result.append(verify_run_record(record, paths))
    if not result:
        issues.append("范围内没有可识别的运行调用；无法确认实际执行顺序")
    return {"records": result, "issues": issues, "complete": bool(complete),
            "scope": relative, "checked_files": checked}


def merge_run_records(records, paired):
    """只在同名双流且唯一调用时关联错误；其他归属保留未知。"""
    commands = [record for record in records if record["command"]]
    unassigned = [record for record in records if not record["command"]]
    if paired and len(commands) == 1 and all(record["location"]["file"] != commands[0]["location"]["file"] for record in unassigned):
        # 同名 stdout/stderr 且只有一次调用时才能合并，空 err 不证明成功。
        for other in unassigned:
            for key in ("errors", "exit_codes", "evidence", "issues"):
                commands[0][key].extend(other[key])
            commands[0]["end"] = commands[0]["end"] or other["end"]
            for role, name in other["names"].items():
                if role in commands[0]["names"] and commands[0]["names"][role] != name:
                    commands[0]["ambiguous"] = True
                    commands[0]["issues"].append("同名 stdout/stderr 的文件路径记录冲突")
                else:
                    commands[0]["names"][role] = name
            for name, values in other["hashes"].items():
                commands[0]["hashes"].setdefault(name, []).extend(values)
        records = commands
    elif unassigned and any(record["errors"] for record in unassigned):
        for record in commands:
            record["ambiguous"] = True
            record["issues"].append("孤立错误无法唯一关联到具体调用，不能判为成功")
    return records


def verify_run_record(record, paths):
    """版本身份与运行状态分开核验；工作目录未知时不读取猜测的源码。"""
    record["run_status"] = job_logs.local_status(record)
    names, hashes = {}, {}
    for role, name in record["names"].items():
        names[role] = scripts_name(name, record["work"])
    for name, values in record["hashes"].items():
        local = scripts_name(name, record["work"])
        if local:
            hashes.setdefault(local, []).extend(values)
    record["hashes"] = hashes
    record["files"] = {}
    for role in dict.fromkeys(["script", "input", "output"] + list(names)):
        item = verify(names.get(role), record, paths if record["work"] is not None else {}, 100 * 1024 * 1024)
        if item["path"] and record["work"] is None:
            item["current"] = None
            item["status"] = "工作目录未知，路径仅为候选"
        record["files"][role] = item
    if record["work"] is None:
        record["issues"].append("工作目录未记录，相对路径暂按项目根候选解释")
    if record["run_status"] != "确认成功":
        record["issues"].append("产物存在或名称带 final 都不能证明成功")
    record["version_status"] = record["files"]["script"]["status"]
    record["output_status"] = record["files"]["output"]["status"]
    record["command"] = record["command"] or {}
    # 不返回内部解析暂存字段和原始日志正文。
    for key in ("names", "hashes", "ambiguous"):
        record.pop(key, None)
    return record


def scripts_name(name, directory):
    """仅拼接安全的项目内候选路径；不会访问所指文件。"""
    if not name:
        return None
    import scripts
    return scripts.candidate(posixpath.join(directory or ".", name))


def save(root, label, data):
    """在工具输出目录新建带时间戳的 JSON，返回报告位置。"""
    folder = scanner.OUTPUT
    if folder.resolve() != folder or folder.is_relative_to(root):
        raise ValueError("输出目录不安全")
    folder.mkdir(exist_ok=True)
    stamp = datetime.now().strftime(label + "_%Y%m%d_%H%M%S_%f")
    target = folder / (stamp + "_" + uuid4().hex + ".json")
    with target.open("x", encoding="utf-8") as stream:
        json.dump({"root": str(root), label: data}, stream, ensure_ascii=False, indent=2)
    return target


def main():
    """从命令行读取项目，打印任务证据并保存完整报告。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    try:
        root = args.root.resolve()
        results = list_jobs(root)
        print("任务 运行 脚本 输入 产物")
        for job in results:
            print(job["id"], job["run_status"], job["version_status"],
                  job["files"]["input"]["status"], job["output_status"])
            for ev in job["evidence"]:
                print(" ", ev["file"], ev["line"], ev.get("text", ""))
            print(" ", *job["issues"])
        print(save(root, "jobs", results))
    except (OSError, ValueError, csv.Error) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
