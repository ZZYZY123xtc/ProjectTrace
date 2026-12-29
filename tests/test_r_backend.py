"""可选 R 后端：假进程覆盖协议和回退，真实 R 仅解析临时合成源码。"""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import r_backend
import scripts
import tool_actions


def response(rows=(), code=0):
    lines = ["PROJECTTRACE_R_PARSE_V1"]
    for line, *fields in rows:
        lines.append(str(line) + "\t" + "\t".join(value.encode("utf-8").hex() for value in fields))
    return subprocess.CompletedProcess([], code, ("\n".join(lines) + "\n").encode("ascii"), b"private error")


class RBackendTests(unittest.TestCase):
    def test_missing_r_uses_existing_python_scanner(self):
        with patch("r_backend.executable", return_value=None), patch("r_backend.subprocess.run") as run:
            result = scripts.inspect_r('ggsave("figure.png")')
        run.assert_not_called()
        self.assertEqual(result["backend"], "python")
        self.assertEqual(result["files"][0]["path"], "figure.png")

    def test_configured_path_and_discovery(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "Rscript.exe"
            path.touch()
            with patch.dict(os.environ, {"PROJECTTRACE_RSCRIPT": str(path)}):
                self.assertEqual(r_backend.executable(), str(path))
        with patch.dict(os.environ, {"PROJECTTRACE_RSCRIPT": "relative/Rscript.exe"}):
            with self.assertRaises(ValueError):
                r_backend.executable()
        with patch.dict(os.environ, {"PROJECTTRACE_RSCRIPT": ""}), patch("r_backend.shutil.which", return_value="found"):
            self.assertEqual(r_backend.executable(), "found")

    def test_process_only_runs_trusted_helper_and_transports_source_as_data(self):
        text = 'stop("DO NOT EXECUTE"); ggsave("图.png")'
        with patch("r_backend.executable", return_value="Rscript"), patch(
                "r_backend.subprocess.run", return_value=response([(1, "ggsave", '"图.png"', "图.png", "", "", "")])) as run:
            calls, reason = r_backend.parse(text)
        self.assertEqual(reason, "")
        self.assertEqual(calls[0]["literal"], "图.png")
        args, kwargs = run.call_args
        self.assertEqual(Path(args[0][-1]), Path(r_backend.__file__).with_name("r_parse.R"))
        self.assertIn("--vanilla", args[0])
        self.assertIn("--default-packages=NULL", args[0])
        self.assertNotIn(text, args[0])
        self.assertEqual(kwargs["input"], text.encode("utf-8"))
        self.assertEqual(kwargs["timeout"], 10)
        self.assertFalse(kwargs.get("shell", False))

    def test_timeout_failure_and_bad_protocol_fall_back_without_error_body(self):
        cases = [subprocess.TimeoutExpired("Rscript", 10), OSError("private path"),
                 response(code=1), response(code=2), subprocess.CompletedProcess([], 0, b"bad protocol", b""),
                 response([(1000, "ggsave", "x", "", "", "", "")])]
        for value in cases:
            with self.subTest(value=type(value).__name__), patch("r_backend.executable", return_value="Rscript"), patch(
                    "r_backend.subprocess.run", **({"side_effect": value} if isinstance(value, Exception) else {"return_value": value})):
                parsed = scripts.inspect_r('ggsave("fallback.png")')
            self.assertEqual(parsed["backend"], "python")
            self.assertFalse(parsed["complete"])
            self.assertEqual(parsed["files"][0]["path"], "fallback.png")
            self.assertNotIn("private", str(parsed))

    def test_official_calls_keep_dynamic_directory_and_conditional_context(self):
        rows = [
            {"line": 4, "function": "ggsave", "expression": '"图.png"', "literal": "图.png",
             "directory": "plots", "directory_expression": '"plots"', "context": "conditional"},
            {"line": 7, "function": "write.csv", "expression": 'file.path(folder, "result.csv")',
             "literal": "", "directory": "", "directory_expression": "", "context": ""}]
        with patch("r_backend.parse", return_value=(rows, "")):
            result = scripts.inspect_r("synthetic")
        self.assertEqual(result["backend"], "r")
        self.assertEqual(result["files"][0]["path"], "plots/图.png")
        self.assertTrue(result["files"][0]["uncertain"])
        self.assertIsNone(result["files"][1]["path"])
        self.assertIn("file.path", result["files"][1]["expression"])

    def test_failed_official_parse_does_not_claim_complete_tool_coverage(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "sample.R").write_text('ggsave("kept.png")', encoding="utf-8")
            with patch("r_backend.parse", return_value=(None, "R 语法解析失败")):
                result, sources = tool_actions.inspect_script(root, {"script": "sample.R"})
        self.assertFalse(result["coverage"]["complete"])
        self.assertEqual(result["outputs"][0]["path"], "kept.png")
        self.assertEqual(sources[0]["line"], 1)

    def test_real_r_parses_multiline_namespace_raw_strings_and_never_evaluates(self):
        try:
            binary = r_backend.executable()
        except ValueError:
            binary = None
        if not binary:
            self.skipTest("没有可用 Rscript，真实 R 解析待本机验证")
        text = ('stop("must not execute")\n'
                'ggplot2::ggsave(\n filename = r"(figure.png)"\n)\n'
                'if (FALSE) { write.csv(x, "result.csv") }\n'
                'f <- function() png("图.png")\n')
        result = scripts.inspect_r(text)
        self.assertEqual(result["backend"], "r", result)
        self.assertEqual([(row["path"], row["line"]) for row in result["files"]],
                         [("figure.png", 2), ("result.csv", 5), ("图.png", 6)])
        self.assertTrue(result["files"][1]["uncertain"])
        self.assertTrue(result["files"][2]["uncertain"])


if __name__ == "__main__":
    unittest.main()
