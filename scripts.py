"""静态分析 Python 与 Shell 脚本。所有命中都只是源码线索。"""

import argparse
import ast
import json
import posixpath
import shlex
from datetime import datetime
from pathlib import Path

import scanner


def argument(call, index, keyword):
    """从调用节点中按位置或关键字找到参数，省略时返回 None。"""
    if index < len(call.args):
        return call.args[index]
    for item in call.keywords:
        if item.arg == keyword:
            return item.value
    return None


def open_hint(call, values):
    """解析 open 的路径和模式，返回行号、参数位置和读写候选。"""
    source = argument(call, 0, "file")
    mode_node = argument(call, 1, "mode")
    mode = "r" if mode_node is None else getattr(mode_node, "value", None)
    role = "未知"
    if isinstance(mode, str) and mode:
        if "+" in mode:
            role = "读写"
        elif mode[0] in "wax":
            role = "输出"
        elif mode[0] == "r":
            role = "输入"
    hint = {"line": call.lineno, "role": role, "path": None, "argv": None,
            "expression": ast.unparse(source) if source else None}
    if isinstance(source, ast.Constant) and isinstance(source.value, str):
        hint["path"] = source.value
    elif isinstance(source, ast.Name) and source.id in values:
        if isinstance(values[source.id], str):
            hint["path"] = values[source.id]
    elif isinstance(source, ast.Subscript) and ast.unparse(source.value) == "sys.argv":
        index = getattr(source.slice, "value", None)
        if type(index) is int:
            hint["argv"] = index
    return hint


def parse_python(text):
    """解析源码文本，返回顶层字面量赋值及直接 open 调用，不导入目标模块。"""
    tree = ast.parse(text)
    values = {}
    assignments = []
    files = []
    for statement in tree.body:
        if isinstance(statement, ast.Assign):
            for target in statement.targets:
                if not isinstance(target, ast.Name):
                    continue
                value = getattr(statement.value, "value", None)
                values.pop(target.id, None)
                if isinstance(value, (str, int, float)):
                    values[target.id] = value
                    assignments.append({"name": target.id, "value": value,
                                        "line": statement.lineno})
        for node in ast.walk(statement):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id == "open":
                    files.append(open_hint(node, values))
    return {"assignments": assignments, "files": files}


def shell_lines(text):
    """合并反斜杠续行，逐条给出起始行号和逻辑行。"""
    pending = ""
    start = 1
    for number, line in enumerate(text.splitlines(), 1):
        if not pending:
            start = number
        if line.endswith("\\") and not line.lstrip().startswith("#"):
            pending += line[:-1]
        else:
            yield start, pending + line
            pending = ""
    if pending:
        yield start, pending + "\\"


def parse_shell(text):
    """提取简单 Python 调用与 SBATCH 指令，复杂语句保留行号和疑点。"""
    result = {"commands": [], "directives": [], "issues": []}
    base = True  # 候选工作目录默认为项目根目录
    for number, line in shell_lines(text):
        if line.strip().startswith("#SBATCH "):
            result["directives"].append({"line": number, "text": line.strip()})
            continue
        try:
            words = shlex.split(line, comments=True)
        except ValueError as error:
            result["issues"].append(f"第 {number} 行 {error}")
            continue
        if not words:
            continue
        if words[0] == "cd":
            base = words[1:] in (["$SLURM_SUBMIT_DIR"], ["${SLURM_SUBMIT_DIR}"])
        if posixpath.basename(words[0]) not in ("python", "python3"):
            continue
        if len(words) < 2 or not words[1].endswith(".py") or not base:
            result["issues"].append(f"第 {number} 行 脚本或工作目录无法确定")
            continue
        if any(char in line for char in ";&|<>"):
            result["issues"].append(f"第 {number} 行 不支持复合命令或重定向")
            continue
        result["commands"].append({"line": number, "script": words[1], "args": words[2:]})
    return result


def candidate(value):
    """只返回项目内的静态相对路径，不展开变量，也不访问候选路径。"""
    if not value or any(char in value for char in "$`*?[]:\\"):
        return None
    name = posixpath.normpath(value)
    if name.startswith("/") or name == ".." or name.startswith("../"):
        return None
    return name


def bind(command, scripts):
    """按脚本相对路径关联源码，把 argv 下标映射到本次命令的参数。"""
    name = candidate(command["script"])
    if name not in scripts or "files" not in scripts[name]:
        command["issue"] = "未找到可解析的项目内 Python 脚本"
        return
    argv = [command["script"]] + command["args"]
    command["files"] = []
    for hint in scripts[name]["files"]:
        item = hint.copy()
        index = item["argv"]
        if index is not None and index < len(argv):
            # 前面的变量或通配符可能展开为多个参数，后面的下标也不再可靠。
            stable = True
            for word in argv[:index + 1]:
                if any(char in word for char in "$`*?[]{}~"):
                    stable = False
            if stable:
                item["path"] = argv[index]
        item["path"] = candidate(item["path"])
        if item["path"] is None:
            item["issue"] = "参数缺失、动态表达式或非项目内相对路径"
        command["files"].append(item)


def inspect_project(root):
    """读取扫描器发现的脚本，先逐文件解析，再关联命令，返回项目报告。"""
    scripts = {}
    for row in scanner.collect(root):
        suffix = row["扩展名"].lower()
        if suffix not in (".py", ".sh", ".sbatch", ".slurm"):
            continue
        name = row["相对路径"]
        path = Path(row["绝对路径"])
        try:
            if path.resolve(strict=True) != path or not path.is_relative_to(root):
                raise ValueError("脚本路径已改变")
            with path.open("rb") as stream:
                data = stream.read(2 * 1024 * 1024 + 1)
            if len(data) > 2 * 1024 * 1024:
                raise ValueError("超过 2 MiB，未解析")
            text = data.decode("utf-8-sig")
            scripts[name] = parse_python(text) if suffix == ".py" else parse_shell(text)
        except (OSError, SyntaxError, ValueError, RecursionError) as error:
            scripts[name] = {"error": str(error)}
    for script in scripts.values():
        for command in script.get("commands", []):
            bind(command, scripts)
    return scripts


def main():
    """接收项目目录，保存带行号的 JSON 报告并输出静态候选。"""
    parser = argparse.ArgumentParser(description="只读分析脚本，默认从项目根目录提交")
    parser.add_argument("root", type=Path)
    root = parser.parse_args().root.resolve()
    folder = scanner.OUTPUT
    if folder.resolve() != folder or folder.is_relative_to(root):
        parser.error("输出目录必须位于扫描范围外且不能重定向")
    try:
        scripts = inspect_project(root)
        folder.mkdir(exist_ok=True)
        target = folder / datetime.now().strftime("scripts_%Y%m%d_%H%M%S_%f.json")
        report = {"root": str(root), "note": "静态候选，假设从项目根目录提交，未验证运行", "scripts": scripts}
        with target.open("x", encoding="utf-8") as stream:
            json.dump(report, stream, ensure_ascii=False, indent=2)
    except (OSError, ValueError, RuntimeError) as error:
        parser.error(str(error))
    print("脚本数", len(scripts), "以下为静态候选")
    for name, script in scripts.items():
        print(name, script.get("error", ""))
        for issue in script.get("issues", []):
            print(" ", issue)
        for cmd in script.get("commands", []):
            print("  行", cmd["line"], cmd["script"], cmd.get("issue", ""))
            for item in cmd.get("files", []):
                print("   Python 行", item["line"], item["role"], item["path"] or "未知")
    print("报告", target)


if __name__ == "__main__":
    main()
