"""可选的本机 R 语法解析；目标源码只作为 stdin 数据，绝不 source/eval。"""
import os
from pathlib import Path
import shutil
import subprocess


def executable():
    """显式路径优先；只查 PATH，不搜索科研目录或自动安装。"""
    configured = os.environ.get("PROJECTTRACE_RSCRIPT", "").strip().strip('"')
    if configured:
        path = Path(configured)
        if not path.is_absolute() or not path.is_file():
            raise ValueError("PROJECTTRACE_RSCRIPT 必须是现有 Rscript 可执行文件的完整路径")
        if path.name.lower() not in {"rscript", "rscript.exe"}:
            raise ValueError("PROJECTTRACE_RSCRIPT 必须指向 Rscript")
        return str(path)
    return shutil.which("Rscript")


def parse(text):
    """返回官方语法树提取的调用，或明确的回退原因；不泄露 R 的错误正文。"""
    try:
        binary = executable()
        if not binary:
            return None, "未发现 Rscript，使用 Python 静态扫描"
        result = subprocess.run(
            [binary, "--vanilla", "--default-packages=NULL", str(Path(__file__).with_name("r_parse.R"))],
            input=text.encode("utf-8"), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=10, check=False, cwd=Path(__file__).parent,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        if result.returncode:
            detail = "R 语法解析失败" if result.returncode == 2 else "R 解析进程失败"
            return None, detail + "，回退 Python；未确认语法完整性"
        rows = result.stdout.decode("ascii").splitlines()
        if not rows or rows[0] != "PROJECTTRACE_R_PARSE_V1":
            raise ValueError("R 解析返回格式无效")
        calls = []
        for row in rows[1:]:
            fields = row.split("\t")
            if len(fields) != 7:
                raise ValueError("R 解析返回字段无效")
            line = int(fields[0])
            if not 1 <= line <= max(1, len(text.splitlines())):
                raise ValueError("R 解析行号无效")
            values = [bytes.fromhex(value).decode("utf-8") for value in fields[1:]]
            calls.append(dict(zip(("function", "expression", "literal", "directory",
                                   "directory_expression", "context"), values), line=line))
        return calls, ""
    except subprocess.TimeoutExpired:
        return None, "R 语法解析超过 10 秒，回退 Python；未确认语法完整性"
    except (OSError, ValueError, UnicodeError):
        return None, "R 解析器不可用或配置无效，回退 Python；未确认语法完整性"
