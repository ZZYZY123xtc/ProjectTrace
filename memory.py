"""SQLite 项目记忆。只有显式导入或扫描才写入数据库。"""

import argparse
import csv
import os
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

import scanner
import versions


def connect(root, write):
    """输入项目绝对路径和写入开关，检查输出位置并返回数据库连接。"""
    versions.history_folder(root)
    path = scanner.OUTPUT / "projecttrace.db"
    if path.resolve() != path:
        raise ValueError("数据库路径被重定向")
    if not write:
        if not path.exists():
            raise ValueError("尚无数据库，请先使用 --import-csv 或 --scan")
        return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)

    scanner.OUTPUT.mkdir(exist_ok=True)
    schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
    db = sqlite3.connect(path)
    db.execute("PRAGMA foreign_keys = ON")
    db.executescript(schema)
    return db


def insert_file(db, snapshot_id, root, row):
    """检查 CSV 中的路径和哈希，将一条文件记录写入当前事务。"""
    name = row["相对路径"]
    path = root / name
    if ".." in Path(name).parts or path.relative_to(root).as_posix() != name:
        raise ValueError(f"相对路径异常 {name}")
    if path != Path(row["绝对路径"]):
        raise ValueError(f"文件不属于该项目 {name}")
    digest = row["SHA256"]
    if bool(digest) != (row["核验状态"] == "已核验"):
        raise ValueError(f"摘要与状态不符 {name}")
    if digest and (len(digest) != 64 or len(bytes.fromhex(digest)) != 32):
        raise ValueError(f"摘要格式异常 {name}")
    # 缺少摘要时保存为 SQL NULL，避免与空文件的有效哈希混淆。
    db.execute("""
        INSERT INTO file_records
        (snapshot_id, relative_path, size, created, modified, kind, sha256, status)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (snapshot_id, name, int(row["大小（字节）"]), row["创建时间"],
          row["修改时间"], row["文件类型"], digest.lower() or None, row["核验状态"]))


def import_csv(db, root):
    """按扫描时间导入本项目未入库的 Step 02 清单，返回新增快照数。"""
    key = os.path.normcase(str(root))
    count = 0
    # 同一批导入共用一个事务，任意一行出错都会回滚本批写入。
    with db:
        for path in sorted(versions.history_folder(root).glob("scan_*.csv")):
            stamp = datetime.strptime(path.name, "scan_%Y%m%d_%H%M%S_%f.csv")
            time = stamp.isoformat(sep=" ", timespec="microseconds")
            db.execute("INSERT OR IGNORE INTO projects(root) VALUES (?)", (key,))
            project = db.execute("SELECT id FROM projects WHERE root=?", (key,)).fetchone()
            cursor = db.execute("""
                INSERT INTO snapshots(project_id, scanned_at) VALUES (?, ?)
                ON CONFLICT(project_id, scanned_at) DO NOTHING
            """, (project[0], time))
            if cursor.rowcount == 0:
                continue
            for row in versions.load(path).values():
                insert_file(db, cursor.lastrowid, root, row)
            count += 1
    return count


def snapshots(db, root):
    """按时间列出项目的快照编号、时间、文件数和有摘要的文件数。"""
    return db.execute("""
        SELECT s.id, s.scanned_at, COUNT(f.relative_path), COUNT(f.sha256)
        FROM projects p JOIN snapshots s ON p.id = s.project_id
        LEFT JOIN file_records f ON s.id = f.snapshot_id
        WHERE p.root = ?
        GROUP BY s.id ORDER BY s.scanned_at
    """, (os.path.normcase(str(root)),)).fetchall()


def file_history(db, root, name):
    """输入项目和相对路径，按扫描时间返回文件大小、摘要和核验状态。"""
    return db.execute("""
        SELECT s.scanned_at, f.size, f.sha256, f.status
        FROM projects p JOIN snapshots s ON p.id = s.project_id
        LEFT JOIN file_records f ON s.id = f.snapshot_id AND f.relative_path = ?
        WHERE p.root = ? ORDER BY s.scanned_at
    """, (Path(name).as_posix(), os.path.normcase(str(root)))).fetchall()


def compare_latest(db, root):
    """取本项目最近两轮的路径和摘要，复用 Step 02 比较，历史不足返回 None。"""
    history = snapshots(db, root)
    if len(history) < 2:
        return None
    rounds = []
    for snapshot in history[-2:]:
        records = {}
        sql = "SELECT relative_path, sha256 FROM file_records WHERE snapshot_id=?"
        for name, digest in db.execute(sql, (snapshot[0],)):
            records[name] = {"SHA256": digest}
        rounds.append(records)
    return versions.compare(rounds[0], rounds[1])


def run(db, root, args):
    """根据参数执行一次操作并打印结果，默认只列出已入库快照。"""
    if args.scan:
        records = versions.collect(root, args.limit_mb * 1024 * 1024)
        print("新清单", versions.save(versions.history_folder(root), records))
    if args.scan or args.import_csv:
        print("新增入库快照", import_csv(db, root))
    if args.file:
        for time, size, digest, status in file_history(db, root, args.file):
            if size is None:
                print(time, "清单中无此路径")
            else:
                print(time, size, "字节", digest or "-", status)
    elif args.compare:
        groups = compare_latest(db, root)
        if groups is None:
            print("本项目入库快照不足两份")
            return
        for status, names in groups.items():
            print(status, len(names))
            if status != "内容相同":
                for name in names:
                    print("  ", name)
    else:
        print("编号 扫描时间 文件数 已核验数")
        for row in snapshots(db, root):
            print(*row)


def main():
    """解析命令行，按操作选择只读或可写连接，结束后关闭数据库。"""
    parser = argparse.ArgumentParser(description="ProjectTrace 项目记忆，默认列出快照")
    parser.add_argument("root", type=Path, help="项目根目录")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--import-csv", action="store_true", help="导入已有版本清单")
    mode.add_argument("--scan", action="store_true", help="扫描并导入所有待入库清单")
    mode.add_argument("--compare", action="store_true", help="比较最近两份入库快照")
    mode.add_argument("--file", help="按相对路径查询文件历史")
    parser.add_argument("--limit-mb", type=int, default=100, help="扫描上限，单位 MiB")
    args = parser.parse_args()
    try:
        root = args.root.resolve()
        if args.scan and (not root.is_dir() or args.limit_mb < 0):
            parser.error("扫描需要有效目录和非负大小上限")
        with closing(connect(root, args.scan or args.import_csv)) as db:
            run(db, root, args)
    except (OSError, ValueError, RuntimeError, csv.Error, sqlite3.Error) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
