"""Step 05 只读核实调度状态、历史摘要和当前文件。"""
import argparse
import csv
import json
import re
from datetime import datetime
from pathlib import Path

import job_logs
import scanner
import versions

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
        if path.resolve() == path and path.is_relative_to(root):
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


def save(root, label, data):
    """在工具输出目录新建带时间戳的 JSON，返回报告位置。"""
    folder = scanner.OUTPUT
    if folder.resolve() != folder or folder.is_relative_to(root):
        raise ValueError("输出目录不安全")
    folder.mkdir(exist_ok=True)
    target = folder / datetime.now().strftime(label + "_%Y%m%d_%H%M%S_%f.json")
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
