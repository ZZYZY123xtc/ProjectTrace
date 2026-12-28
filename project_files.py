"""通用只读文件工具，返回有边界、带行号的项目观察。"""
import re
import stat
import codecs
from datetime import datetime
from pathlib import PureWindowsPath

EXCLUDED = {".git", ".venv", "venv", "env", "site-packages", "__pycache__",
            "node_modules", ".idea", ".pytest_cache"}
TEXT = {".md", ".txt", ".py", ".sh", ".sbatch", ".slurm", ".out", ".err",
        ".log", ".csv", ".tsv", ".psv", ".json", ".yaml", ".yml", ".toml",
        ".ini", ".cfg", ".r", ".rmd", ".ipynb", ".rhistory", ".qmd", ".nf", ".smk",
        ".stdout", ".stderr"}
CODE = {".r", ".py", ".sh", ".bash", ".zsh", ".rmd", ".qmd", ".ipynb",
        ".jl", ".pl", ".nf", ".smk", ".sbatch", ".slurm"}


def readable(role, path):
    """按真实相对路径分类，日志目录优先于扩展名。"""
    parts = [part.lower() for part in path.parts]
    name, suffix = path.name.lower(), path.suffix.lower()
    if any(part.startswith(".") for part in parts[:-1]) or (name.startswith(".") and name != ".rhistory"):
        return False
    if any(part in {"00-log", "log", "logs", "history"} for part in parts[:-1]):
        return role == "Run" and suffix in {".out", ".err", ".stdout", ".stderr", ".log", ".txt", ".psv", ".json"}
    terminal_text = suffix == ".txt" and re.match(r"^(terminal|console|session|history|stdout|stderr)(?:[_.-]|$)", name)
    if terminal_text or suffix in {".out", ".err", ".stdout", ".stderr", ".log", ".rhistory"} or name in {
            ".rhistory", "sacct.psv", "terminal.txt", "stdout", "stderr", "stdout.txt",
            "stderr.txt", "terminal.log", "console.txt", "history.txt", "session.txt"}:
        return role == "Run"
    if role == "Run":
        return False
    if role == "Code":
        return suffix in CODE | {".json", ".yaml", ".yml", ".toml", ".ini", ".cfg"}
    return role == "Trace" and suffix in {".md", ".txt"}


def safe_path(root, relative):
    """检查每一级目录，不跟随符号链接、目录联接或越界路径。"""
    name = PureWindowsPath(relative)
    if name.anchor or ".." in name.parts or ":" in relative or "\0" in relative:
        raise ValueError("只允许项目内相对路径")
    path = root
    for part in name.parts:
        if part.endswith((".", " ")) or "~" in part:
            raise ValueError("拒绝路径别名")
        path = path / part
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("不跟随链接或目录联接")
    if not path.resolve(strict=True).is_relative_to(root):
        raise ValueError("路径超出项目范围")
    return path


def excluded(path):
    """环境目录通过名称或 pyvenv.cfg 识别，返回可见的排除原因。"""
    if path.name.lower() in EXCLUDED:
        return "依赖、缓存或版本管理目录"
    if path.is_dir() and (path / "pyvenv.cfg").is_file():
        return "Python 虚拟环境"
    return ""


def redact(text):
    """隐藏常见凭据和绝对机器路径；其他科研片段需由用户决定是否联网。"""
    text = re.sub(r"(?i)\bsk-[\w-]+", "[密钥已隐藏]", text)
    text = re.sub(r"(?i)(bearer\s+)\S+", r"\1[已隐藏]", text)
    text = re.sub(r"""(?i)(["']?(?:api[_-]?key|password|secret|token)["']?\s*[:=]\s*)[^\r\n]+""",
                  r"\1[已隐藏]", text)
    text = re.sub(r"""(?i)[a-z]:[\\/][^\s"'<>]*|/(?:home|Users|share)/[^\s"'<>]*""",
                  "[绝对路径已隐藏]", text)
    return text


def text_lines(root, relative):
    """只读取支持的文本格式，最多 1 MiB；敏感文件和二进制文件拒绝读取。"""
    path = safe_path(root, relative)
    if path.name.lower().startswith(".env") or path.suffix.lower() in {".pem", ".key"}:
        raise ValueError("不读取凭据文件")
    with path.open("rb") as stream:
        data = stream.read(1024 * 1024 + 1)
    if b"PRIVATE KEY-----" in data or len(data) > 1024 * 1024:
        raise ValueError("二进制或超过 1 MiB，请使用专用工具")
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = data.decode("utf-16")
        if "\0" in text or "PRIVATE KEY-----" in text:
            raise ValueError("二进制或凭据文件")
        return text.splitlines()
    if b"\0" in data:
        raise ValueError("二进制文件")
    try:
        return data.decode("utf-8-sig").splitlines()
    except UnicodeDecodeError:
        return data.decode("gb18030").splitlines()


def list_directory(root, args):
    """列出一层目录并分页，排除项仍显示原因，目录不自动递归。"""
    path = safe_path(root, args.get("path", "."))
    entries = sorted(path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    offset = args.get("offset", 0)
    rows = []
    for item in entries[offset:offset + 60]:
        name = item.relative_to(root).as_posix()
        try:
            checked = safe_path(root, name)
            rows.append({"path": name, "type": "目录" if checked.is_dir() else "文件",
                         "excluded": excluded(checked)})
        except (ValueError, OSError):
            rows.append({"path": name, "type": "跳过", "excluded": "链接或无法访问"})
    more = offset + 60 < len(entries)
    return {"entries": rows, "next_offset": offset + 60 if more else None}, [
        {"file": path.relative_to(root).as_posix(), "kind": "目录清单"}]


def walk(root, relative, include, status=None):
    """遍历选定子目录，默认剪除环境目录；返回扫描上限内的路径。"""
    pending = [safe_path(root, relative)]
    status = status if status is not None else {}
    status.update({"complete": True, "skipped": 0})
    if pending[0].is_file():
        yield pending[0]
        return
    visited = 0
    while pending and visited < 5000:
        folder = pending.pop()
        for path in sorted(folder.iterdir(), key=lambda p: p.name.lower()):
            visited += 1
            if visited > 5000:
                status["complete"] = False
                return
            try:
                path = safe_path(root, path.relative_to(root).as_posix())
                if path.is_dir():
                    if include or not excluded(path):
                        pending.append(path)
                elif path.is_file():
                    yield path
            except (OSError, ValueError):
                status["skipped"] += 1
                continue
    if pending:
        status["complete"] = False


def search_files(root, args):
    """按文件名片段搜索并分页，记录默认排除和扫描范围限制。"""
    rows, status, counts = [], {}, {}
    for path in walk(root, args.get("path", "."), args.get("include_excluded", False), status):
        suffix = path.suffix.lower()
        if args.get("name", "").casefold() not in path.name.casefold():
            continue
        if args.get("extension") and suffix != args["extension"].lower():
            continue
        if args.get("kind") == "code" and suffix not in CODE and path.name.lower() not in {"snakefile", "makefile"}:
            continue
        info = path.stat()
        rows.append({"path": path.relative_to(root).as_posix(), "bytes": info.st_size,
                     "extension": suffix, "modified": datetime.fromtimestamp(info.st_mtime).isoformat()})
        counts[suffix or "无扩展名"] = counts.get(suffix or "无扩展名", 0) + 1
    offset = args.get("offset", 0)
    page = rows[offset:offset + 60]
    return {"matches": page, "total_matches": len(rows), "by_extension": counts, **status,
            "next_offset": offset + 60 if offset + 60 < len(rows) else None,
            "scope": "每次最多检查 5000 个目录项；默认排除环境、依赖与缓存"}, [
                {"file": row["path"], "kind": "文件属性"} for row in page] + [
                {"file": args.get("path", "."), "kind": "文件统计", "count": len(rows),
                 "complete": status["complete"], "filters": {
                     key: args[key] for key in ("name", "extension", "kind") if key in args}}]


def read_file(root, args):
    """流式读取文本分页，不因日志大于 1 MiB 而拒绝整份文件。"""
    path = safe_path(root, args["path"])
    if path.name.lower().startswith(".env") or path.suffix.lower() in {".pem", ".key"}:
        raise ValueError("不读取凭据文件")
    try:
        return read_page(path, args, text_encoding(path))
    except UnicodeDecodeError:
        return read_page(path, args, "gb18030")


def text_encoding(path):
    """识别常见文本编码并拒绝明显二进制或私钥内容。"""
    with path.open("rb") as stream:
        sample = stream.read(8192)
    if sample.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16"
    if b"\0" in sample or b"PRIVATE KEY-----" in sample:
        raise ValueError("二进制或凭据文件")
    try:
        codecs.getincrementaldecoder("utf-8-sig")().decode(sample, final=False)
        return "utf-8-sig"
    except UnicodeDecodeError:
        return "gb18030"


def read_page(path, args, encoding):
    """读取最多 80 行，返回 next_start；未到文件末尾时不猜测总行数。"""
    start = args.get("start", 1)
    count = min(args.get("count", 40), 80)
    rows, sources = [], []
    last, more = 0, False
    with path.open(encoding=encoding) as stream:
        for number, line in enumerate(stream, 1):
            last = number
            if number < start:
                continue
            if len(rows) == count:
                more = True
                break
            text = redact(line.rstrip("\r\n"))
            rows.append({"line": number, "text": text[:400], "truncated": len(text) > 400})
            sources.append({"file": args["path"], "line": number})
    return {"path": args["path"], "lines": rows, "total_lines": None if more else last,
            "next_start": start + len(rows) if more else None}, sources


def search_text(root, args, allowed=None):
    """在有限文本范围内进行普通字符串搜索，返回位置供继续读取。"""
    rows, sources = [], []
    checked, skipped, status, limited = 0, 0, {}, False
    for path in walk(root, args.get("path", "."), args.get("include_excluded", False), status):
        if checked >= 200:
            break
        if path.suffix.lower() not in TEXT and path.name.lower() not in {".rhistory", "stdout", "stderr"}:
            continue
        if allowed is not None and not allowed(path):
            continue
        checked += 1
        name = path.relative_to(root).as_posix()
        try:
            encoding = text_encoding(path)
            with path.open(encoding=encoding, errors="replace") as stream:
                size = 0
                for i, text in enumerate(stream, 1):
                    size += len(text)
                    if size > 1024 * 1024:
                        limited = True
                        break
                    if args["query"].casefold() in text.casefold():
                        rows.append({"path": name, "line": i, "text": redact(text.rstrip())[:400]})
                        sources.append({"file": name, "line": i})
                        if len(rows) == 40:
                            return {"matches": rows, "limited": True}, sources
        except (OSError, ValueError, UnicodeError):
            skipped += 1
            continue
    return {"matches": rows, "limited": limited or checked >= 200 or not status.get("complete", False),
            "skipped": skipped,
            "scope": "最多200份文本、每份前1Mi字符、5000个目录项；超限可缩小范围或用read_file续读"}, sources
