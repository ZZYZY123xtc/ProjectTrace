"""Step 02：显式扫描保存快照，--compare 只查询最近两份快照。"""

import argparse
import csv
import hashlib
import os
from datetime import datetime
from pathlib import Path

import scanner


def file_hash(path, limit):
    """输入文件路径和字节上限，分块计算 SHA-256，返回摘要或未核验原因。"""
    try:
        before = path.stat()
        if before.st_size > limit:
            return "", "超过上限"
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            remaining = before.st_size
            while remaining:
                block = stream.read(min(1024 * 1024, remaining))
                if not block:
                    return "", "读取时发生变化"
                digest.update(block)
                remaining -= len(block)
        after = path.stat()
        if (before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_ino, after.st_size, after.st_mtime_ns
        ):
            return "", "读取时发生变化"
        return digest.hexdigest(), "已核验"
    except OSError as error:
        return "", f"读取失败 {error}"


def collect(root, limit):
    """输入绝对根目录和字节上限，为扫描记录补充摘要，返回按相对路径索引的字典。"""
    records = {}
    for row in scanner.collect(root):
        path = Path(row["绝对路径"])
        if path.resolve() != path or not path.is_relative_to(root):
            raise ValueError(f"文件路径已改变 {path}")
        row["SHA256"], row["核验状态"] = file_hash(path, limit)
        records[row["相对路径"]] = row
    return records


def compare(old, new):
    """输入两轮记录，按路径和摘要比较，返回各状态对应的路径列表。"""
    groups = {"新增": [], "删除": [], "内容修改": [], "内容相同": [], "未核验": []}
    for name in sorted(set(old) | set(new)):
        if name not in old:
            status = "新增"
        elif name not in new:
            status = "删除"
        elif not old[name]["SHA256"] or not new[name]["SHA256"]:
            status = "未核验"
        elif old[name]["SHA256"] != new[name]["SHA256"]:
            status = "内容修改"
        else:
            status = "内容相同"
        groups[status].append(name)
    return groups


def history_folder(root):
    """输入已解析的根目录，用完整路径隔离各项目的历史，返回安全的输出位置。"""
    key = hashlib.sha256(os.path.normcase(str(root)).encode("utf-8")).hexdigest()
    folder = scanner.OUTPUT / ("history_" + key)
    if scanner.OUTPUT.is_relative_to(root) or folder.resolve() != folder:
        raise ValueError("输出必须位于扫描范围外且不能重定向")
    return folder


def save(folder, records):
    """输入历史目录和记录，先写临时文件，完整写入后返回正式 CSV 路径。"""
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    target = folder / f"scan_{stamp}.csv"
    temporary = target.with_suffix(".tmp")
    fields = scanner.FIELDS + ["SHA256", "核验状态"]
    with temporary.open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(records.values())
    temporary.rename(target)
    return target


def load(path):
    """输入历史 CSV 路径，读取清单并恢复相对路径索引，返回记录字典。"""
    records = {}
    if path.resolve(strict=True) != path:
        raise ValueError("历史文件路径被重定向")
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != scanner.FIELDS + ["SHA256", "核验状态"]:
            raise ValueError(f"历史清单列名异常 {path}")
        for row in reader:
            name = row["相对路径"]
            if not name or name in records or row["核验状态"] is None:
                raise ValueError(f"历史清单记录异常 {path}")
            records[name] = row
    return records


def show_current(records):
    """输入本轮记录，打印未核验原因及同内容文件组，无返回值。"""
    copies = {}
    print("当前清单文件数", len(records))
    for name, row in records.items():
        digest = row["SHA256"]
        if not digest:
            print("未核验", name, row["核验状态"])
            continue
        if digest not in copies:
            copies[digest] = []
        copies[digest].append(name)
    for names in copies.values():
        if len(names) > 1:
            print("同内容文件", " | ".join(names))


def run(root, limit, query):
    """输入根目录、字节上限和查询开关，按需保存并显示最近两轮差异。"""
    folder = history_folder(root)
    history = sorted(folder.glob("scan_*.csv"))
    if not query:
        records = collect(root, limit)
        history.append(save(folder, records))
    if not history:
        print("尚无快照，请先扫描")
        return
    print("当前快照", history[-1])
    current = load(history[-1])
    show_current(current)
    if len(history) == 1:
        print("仅有一份快照，尚无可比较的历史版本")
        return
    print("上一快照", history[-2].name)
    groups = compare(load(history[-2]), current)
    for status, names in groups.items():
        print(status, len(names))
        if status != "内容相同":
            for name in names:
                print("  ", name)


def main():
    """读取命令行参数，检查目录和限制后执行扫描或查询。"""
    parser = argparse.ArgumentParser(description="ProjectTrace 文件版本比较")
    parser.add_argument("root", type=Path, help="项目目录")
    parser.add_argument("--compare", action="store_true", help="仅比较最近两份已有清单")
    parser.add_argument("--limit-mb", type=int, default=100, help="单文件上限，默认 100 MiB")
    args = parser.parse_args()
    try:
        root = args.root.resolve(strict=True)
        if not root.is_dir() or args.limit_mb < 0:
            parser.error("请输入有效目录和非负大小上限")
        run(root, args.limit_mb * 1024 * 1024, args.compare)
    except (OSError, ValueError, RuntimeError, csv.Error) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
