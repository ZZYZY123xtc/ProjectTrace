"""静态分析 R、Python 与简单 Shell；所有命中都只是源码线索。"""

import argparse
import ast
import json
import posixpath
import re
import shlex
from datetime import datetime
from pathlib import Path

import scanner
import project_files
import r_backend


R_FILES = {
    "source": ("调用", 0, "file"),
    "read.csv": ("输入", 0, "file"), "read.table": ("输入", 0, "file"),
    "read.delim": ("输入", 0, "file"), "readRDS": ("输入", 0, "file"),
    "write.csv": ("输出", 1, "file"), "write.table": ("输出", 1, "file"),
    "saveRDS": ("输出", 1, "file"), "ggsave": ("输出", 0, "filename"),
    "save": ("输出", 99, "file"),
    "png": ("输出", 0, "filename"), "pdf": ("输出", 0, "file"),
}


def r_tokens(text):
    """有限词法扫描：跳过注释，字符串作为整体，保留原文位置和行号。"""
    pattern = r"""(?P<string>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')|(?P<comment>\#[^\n]*)|(?P<space>\s+)|(?P<name>[A-Za-z_.][A-Za-z0-9_.]*)|(?P<op><-|<<-|::|==|!=|<=|>=)|(?P<other>.)"""
    tokens, line = [], 1
    for match in re.finditer(pattern, text):
        if match.lastgroup == "other" and match[0] in {"'", '"'}:
            tokens.append({"value": match[0], "kind": "invalid", "line": line,
                           "start": match.start(), "end": match.end()})
            break
        if match.lastgroup not in {"space", "comment"}:
            tokens.append({"value": match[0], "kind": match.lastgroup,
                           "line": line, "start": match.start(), "end": match.end()})
        line += match[0].count("\n")
    return tokens


def r_arguments(tokens, opening):
    """按括号深度分割参数；不计算表达式，也不递归调用解析器。"""
    args, start, depth = [], opening + 1, 0
    for index in range(start, len(tokens)):
        value = tokens[index]["value"]
        if tokens[index]["kind"] == "string":
            continue
        if value in {"(", "[", "{"}:
            depth += 1
        elif value == ")" and depth == 0:
            if start < index:
                args.append(tokens[start:index])
            return args, index
        elif value in {")", "]", "}"}:
            depth -= 1
        elif value == "," and depth == 0:
            args.append(tokens[start:index])
            start = index + 1
    return [], None


def r_value(tokens, constants):
    """仅识别一个字符串或已知常量；不展开变量、拼接、函数调用。"""
    if len(tokens) != 1:
        return None
    token = tokens[0]
    if token["kind"] == "name":
        return constants.get(token["value"])
    if token["kind"] == "string":
        try:
            value = ast.literal_eval(token["value"])
            return value if isinstance(value, str) else None
        except (SyntaxError, ValueError):
            pass
    return None


def r_path_argument(args, position, keyword):
    """命名参数优先，位置参数不把其他命名参数计入。"""
    positional = []
    for arg in args:
        if len(arg) >= 2 and arg[0]["kind"] == "name" and arg[1]["value"] == "=":
            if arg[0]["value"] == keyword:
                return arg[2:]
        else:
            positional.append(arg)
    return positional[position] if len(positional) > position else []


def parse_r(text):
    """R 常见文件调用的静态线索，不是完整 R 语法解析，也不执行 R。"""
    tokens = r_tokens(text)
    result = {"files": [], "issues": [], "assumptions": [
        "相对路径暂以项目根为工作目录；未验证真实工作目录和函数是否被重定义"]}
    constants, uncertain, working_directory = {}, False, True
    depth, parentheses = 0, 0
    for index, token in enumerate(tokens):
        name, line = token["value"], token["line"]
        if token["kind"] == "invalid":
            result["issues"].append(f"第 {line} 行字符串未闭合，后续未解析")
            break
        if token["kind"] != "name":
            if token["kind"] != "string":
                depth += 1 if name in {"(", "[", "{"} else -1 if name in {")", "]", "}"} else 0
                parentheses += 1 if name == "(" else -1 if name == ")" else 0
            continue
        if name in {"if", "else", "for", "while", "repeat", "function"}:
            # 条件或函数中的赋值不向后冒充确定的常量。
            uncertain = True
            constants.clear()
            result["issues"].append(f"第 {line} 行含条件、循环或函数体；此后线索保守标为不确定")
        assignment = tokens[index + 1]["value"] if index + 1 < len(tokens) else ""
        if assignment in {"<-", "=", "<<-"} and not (assignment == "=" and parentheses > 0):
            constants.pop(name, None)
            if depth == 0 and not uncertain and index + 2 < len(tokens):
                end = index + 3
                # 只接受一条完整的简单赋值，拒绝 paste0(...)、变量拼接等。
                if end == len(tokens) or tokens[end]["line"] > line or tokens[end]["value"] == ";":
                    value = r_value(tokens[index + 2:end], constants)
                    if value is not None:
                        constants[name] = value
        if index + 1 >= len(tokens) or tokens[index + 1]["value"] != "(":
            continue
        if name == "setwd":
            working_directory = False
            result["issues"].append(f"第 {line} 行 setwd 改变工作目录；后续相对路径无法定位")
        if name not in R_FILES:
            continue
        args, closing = r_arguments(tokens, index + 1)
        role, position, keyword = R_FILES[name]
        expression = r_path_argument(args, position, keyword)
        value = r_value(expression, constants)
        path = candidate(value) if working_directory else None
        issues = []
        if name == "ggsave":
            directory_arg = r_path_argument(args, 99, "path")
            if directory_arg:
                directory = r_value(directory_arg, constants)
                path = candidate(posixpath.join(directory, value)) if directory is not None and value is not None and working_directory else None
        if closing is None:
            path = None
            issues.append("调用括号未闭合")
        if path is None:
            issues.append("动态表达式、未知工作目录或非项目内相对路径")
        if uncertain:
            issues.append("控制流或函数体未解析，不能确定是否发生")
        expression_text = text[expression[0]["start"]:expression[-1]["end"]] if expression else ""
        result["files"].append({"line": line, "function": name, "role": role,
                                "path": path, "expression": expression_text[:400],
                                "uncertain": uncertain or path is None, "issues": issues})
        result["issues"].extend(f"第 {line} 行 {issue}" for issue in issues)
    return result


def inspect_r(text):
    """优先使用官方语法解析，保持现有静态候选格式和 Python 回退。"""
    calls, reason = r_backend.parse(text)
    if calls is None:
        result = parse_r(text)
        result["backend"] = "python"
        result["backend_note"] = reason
        if not reason.startswith("未发现 Rscript"):
            result["complete"] = False
            result["issues"].append(reason)
        return result
    result = {"files": [], "issues": [], "backend": "r",
              "backend_note": "R 官方语法解析；目标表达式未执行", "complete": True,
              "assumptions": ["相对路径按项目根解释；函数可能被重定义；声明输出不代表实际生成"]}
    changed_directory = any(row["function"] == "setwd" for row in calls)
    for row in calls:
        name = row["function"]
        if name not in R_FILES:
            continue
        path = candidate(row["literal"]) if row["literal"] and not changed_directory else None
        expression = row["expression"]
        if row["directory_expression"]:
            path = candidate(posixpath.join(row["directory"], row["literal"])) if (
                row["directory"] and row["literal"] and not changed_directory) else None
            expression = "filename=" + expression + ", path=" + row["directory_expression"]
        issues = []
        if path is None:
            issues.append("动态表达式、未知工作目录或非项目内相对路径，未解析")
        if row["context"]:
            issues.append("位于控制流或函数体，是否执行未核验")
        result["files"].append({"line": row["line"], "function": name,
            "role": R_FILES[name][0], "path": path, "expression": expression[:400],
            "uncertain": bool(issues), "issues": issues})
        result["issues"].extend(f"第 {row['line']} 行 {issue}" for issue in issues)
    return result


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
    issues = []
    for statement in tree.body:
        conditional = isinstance(statement, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try,
                                               ast.With, ast.AsyncWith, ast.FunctionDef,
                                               ast.AsyncFunctionDef, ast.ClassDef))
        if conditional:
            for node in ast.walk(statement):
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                    values.pop(node.id, None)
            issues.append(f"第 {statement.lineno} 行控制流或函数体未解析，内部文件关系不确定")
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
                    hint = open_hint(node, values)
                    hint["uncertain"] = conditional or hint["path"] is None
                    files.append(hint)
    return {"assignments": assignments, "files": files, "issues": issues}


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
    """提取简单 Python、Rscript、Shell 调用，复杂语句保留缺口。"""
    result = {"commands": [], "directives": [], "issues": []}
    base = True  # 候选工作目录默认为项目根目录
    uncertain = False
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
        if words[0] in {"if", "elif", "else", "for", "while", "until", "case", "function"} or "{" in line:
            uncertain = True
            result["issues"].append(f"第 {number} 行控制流或函数体未解析，后续调用不确定")
        if words[0] == "cd":
            base = words[1:] in (["$SLURM_SUBMIT_DIR"], ["${SLURM_SUBMIT_DIR}"])
        program = posixpath.basename(words[0])
        suffixes = {"python": (".py",), "python3": (".py",), "Rscript": (".r",),
                    "bash": (".sh",), "sh": (".sh",), "source": (".sh",)}
        if program not in suffixes:
            continue
        if len(words) < 2 or not words[1].lower().endswith(suffixes[program]) or not base:
            result["issues"].append(f"第 {number} 行 脚本或工作目录无法确定")
            result["commands"].append({"line": number, "script": None, "args": [],
                                       "role": "调用", "expression": line[:400], "uncertain": True})
            continue
        if any(char in line for char in ";&|<>"):
            result["issues"].append(f"第 {number} 行 不支持复合命令或重定向")
            continue
        result["commands"].append({"line": number, "script": candidate(words[1]),
                                   "role": "调用", "function": program, "args": words[2:],
                                   "uncertain": uncertain})
    return result


def candidate(value):
    """只返回项目内的静态相对路径，不展开变量，也不访问候选路径。"""
    if not isinstance(value, str) or any(char in value for char in ("\0", "\r", "\n")):
        return None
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
        index = item.get("argv")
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
        if suffix not in (".py", ".r", ".sh", ".bash", ".sbatch", ".slurm"):
            continue
        name = row["相对路径"]
        path = Path(row["绝对路径"])
        try:
            if not project_files.readable("Code", Path(name)):
                continue
            if path.resolve(strict=True) != path or not path.is_relative_to(root):
                raise ValueError("脚本路径已改变")
            text = "\n".join(project_files.text_lines(root, name))
            parser = parse_python if suffix == ".py" else parse_r if suffix == ".r" else parse_shell
            scripts[name] = parser(text)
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
