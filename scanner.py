"""只读扫描本地项目，导出文件清单。"""

import argparse
import csv
import stat
from datetime import datetime
from pathlib import Path


OUTPUT = Path(__file__).resolve().parent / "output"
FIELDS = ["文件名", "绝对路径", "相对路径", "扩展名", "大小（字节）", "创建时间", "修改时间", "文件类型"]
TYPES = {
    ".py": "Python 脚本",
    ".sh": "Shell 脚本",
    ".sbatch": "Slurm 提交脚本",
    ".slurm": "Slurm 提交脚本",
    ".out": "标准输出日志",
    ".err": "标准错误日志",
    ".log": "普通日志",
    ".psv": "PSV 表格",
    ".tsv": "TSV 表格",
    ".csv": "CSV 表格",
    ".md": "Markdown 文档",
    ".txt": "文本文件",
}


def file_record(root, path, info):
    """输入根目录、文件路径和属性，整理为一行 CSV 所需的字典。"""
    # Windows Python 3.11 的 st_ctime 是创建时间。时间按本机时区显示。
    created = datetime.fromtimestamp(info.st_ctime)
    modified = datetime.fromtimestamp(info.st_mtime)
    return {
        "文件名": path.name,
        "绝对路径": str(path),
        "相对路径": path.relative_to(root).as_posix(),
        "扩展名": path.suffix,
        "大小（字节）": info.st_size,
        "创建时间": created.isoformat(sep=" ", timespec="seconds"),
        "修改时间": modified.isoformat(sep=" ", timespec="seconds"),
        "文件类型": TYPES.get(path.suffix.lower(), "其他"),
    }


def collect(root):
    """输入项目路径，逐层访问子目录，返回所有普通文件的记录列表。"""
    root = Path(root).resolve(strict=True)
    rows = []
    pending = [root]
    while pending:
        folder = pending.pop()
        for path in folder.iterdir():
            info = path.lstat()
            # 跳过 Windows 重解析点（包括目录联接），避免越界或循环。
            if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                print("跳过重解析点", path)
                continue
            if not path.resolve(strict=True).is_relative_to(root):
                raise ValueError(f"路径超出项目范围 {path}")
            if stat.S_ISDIR(info.st_mode):
                pending.append(path)
            elif stat.S_ISREG(info.st_mode):
                # 文件大小可以为零，空日志也要记录。
                rows.append(file_record(root, path, info))
    return rows


def export_csv(root, rows):
    """输入项目绝对路径和记录列表，在工具目录新建 CSV，返回输出路径。"""
    folder = OUTPUT.resolve()
    if folder.is_relative_to(root) or folder != OUTPUT:
        raise ValueError("请确保工具的 output 位于扫描范围之外且未重定向")
    folder.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    target = folder / f"scan_{stamp}.csv"
    # x 表示只新建，已有同名文件时不会覆盖。
    with target.open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    return target


def print_summary(rows):
    """输入记录列表，累计大小、空文件数和各类数量，打印统计，无返回值。"""
    counts = {}
    total = 0
    empty = 0
    for row in rows:
        kind = row["文件类型"]
        counts[kind] = counts.get(kind, 0) + 1
        total += row["大小（字节）"]
        if row["大小（字节）"] == 0:
            empty += 1
    print(f"共 {len(rows)} 个文件，{total} 字节，其中空文件 {empty} 个")
    for kind in sorted(counts):
        print(kind, counts[kind])


def main():
    """从命令行读取目录，扫描并导出清单，打印结果或报错，无返回值。"""
    parser = argparse.ArgumentParser(description="ProjectTrace 只读文件扫描")
    parser.add_argument("root", type=Path, help="待扫描的项目目录")
    args = parser.parse_args()
    try:
        root = args.root.resolve(strict=True)
        if not root.is_dir():
            parser.error(f"需要目录路径 {root}")
        rows = collect(root)
        target = export_csv(root, rows)
    except (OSError, ValueError, RuntimeError) as error:
        parser.error(str(error))
    print_summary(rows)
    print("清单已保存到", target)


if __name__ == "__main__":
    main()
