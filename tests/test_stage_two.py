"""第二阶段：只用临时合成项目、假决策和真实只读工具，不运行被调查脚本。"""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openai.types.chat import ChatCompletionMessage
import agent_loop
import agent_state
import impact
import job_logs
import jobs
import lineage
import model_messages
import project_files
import report
import scripts
import tools


class StageTwoTests(unittest.TestCase):
    def setUp(self):
        backend = patch("r_backend.executable", return_value=None)
        backend.start()
        self.addCleanup(backend.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
        return path

    def digest(self, name):
        return hashlib.sha256((self.root / name).read_bytes()).hexdigest()

    def context(self):
        return agent_state.start(self.root, "合成调查", "测试", 30)

    def deliver(self, ctx, role, name, args):
        result = tools.call_tool(ctx, role, name, args)
        self.assertTrue(result["ok"], result["error"])
        key = {"Code": "code", "Run": "runs"}[role]
        ctx[key].append({"summary": "测试交付", "evidence_ids": result["evidence_ids"],
                         "gaps": [], "records": [result]})
        return result["data"]

    def successful_log(self, name="run.log", script="analysis.R", output="result.csv"):
        self.write(name, "CWD=.\nSTART=2026-01-01T10:00:00\n"
                   f"Rscript --vanilla {script}\nOUTPUT={output}\n"
                   f"{self.digest(script)}  {script}\n"
                   f"{self.digest(output)}  {output}\n"
                   "EXIT_CODE=0\nEND=2026-01-01T10:01:00\n")

    def test_r_literals_constants_named_arguments_and_line_numbers(self):
        text = ('input <- "data.csv"\nsource("helpers.R")\n'
                'x <- read.csv(\n file = input\n)\n'
                'read.table("more.tsv")\nreadRDS("in.rds")\n'
                'write.csv(x, file="out.csv")\nwrite.table(x, "out.tsv")\n'
                'saveRDS(x, "out.rds")\nggsave(filename="plot.png", path="figures")\n')
        parsed = scripts.parse_r(text)
        self.assertEqual([item["path"] for item in parsed["files"]],
                         ["helpers.R", "data.csv", "more.tsv", "in.rds",
                          "out.csv", "out.tsv", "out.rds", "figures/plot.png"])
        self.assertEqual(parsed["files"][1]["line"], 3)
        self.assertEqual(parsed["files"][0]["role"], "调用")
        self.assertFalse(parsed["issues"])
        self.assertTrue(parsed["assumptions"])

    def test_r_comments_and_quoted_code_are_not_calls(self):
        parsed = scripts.parse_r('# source("fake.R")\nnote <- \'read.csv("fake.csv")\'\n'
                                 'base::read.csv("real.csv") # readRDS("fake.rds")\n')
        self.assertEqual([item["path"] for item in parsed["files"]], ["real.csv"])
        self.assertEqual(parsed["files"][0]["line"], 3)

    def test_r_dynamic_reassignment_does_not_reuse_old_constant(self):
        parsed = scripts.parse_r('p <- "old.csv"\np <- paste0(prefix, ".csv")\n'
                                 'read.csv(p)\nwrite.csv(x, file.path(base, "out.csv"))\n')
        self.assertTrue(all(item["path"] is None for item in parsed["files"]))
        self.assertEqual(parsed["files"][0]["expression"], "p")
        self.assertIn("file.path", parsed["files"][1]["expression"])
        self.assertTrue(parsed["issues"])

    def test_r_named_argument_does_not_overwrite_same_named_constant(self):
        parsed = scripts.parse_r('file <- "data.csv"\nread.csv(file=file)\nread.table(file)\n')
        self.assertEqual([item["path"] for item in parsed["files"]], ["data.csv", "data.csv"])

    def test_unclosed_r_string_does_not_invent_a_call(self):
        parsed = scripts.parse_r('note <- "unfinished\nread.csv(\'fake.csv\')')
        self.assertEqual(parsed["files"], [])
        self.assertTrue(any("未闭合" in issue for issue in parsed["issues"]))

    def test_r_unknown_working_directory_and_control_flow(self):
        parsed = scripts.parse_r('if (flag) { source("branch.R") }\n'
                                 'setwd(folder)\nread.csv("data.csv")\n')
        self.assertTrue(parsed["files"][0]["uncertain"])
        self.assertIsNone(parsed["files"][1]["path"])
        self.assertTrue(any("工作目录" in issue for issue in parsed["issues"]))

    def test_r_external_paths_are_unresolved_without_io(self):
        with patch("builtins.open", side_effect=AssertionError("静态解析不能读文件")):
            parsed = scripts.parse_r('source("../outside.R")\nread.csv("/outside/data.csv")\n')
        self.assertTrue(all(item["path"] is None for item in parsed["files"]))

    def test_mixed_r_python_shell_are_inspected_without_execution(self):
        self.write("analysis.R", 'x <- read.csv("data.csv")\nwrite.csv(x, "out.csv")\n')
        self.write("helper.py", 'open("python.csv", "w")\n')
        self.write("pipeline.sh", "Rscript analysis.R\npython helper.py\nbash next.sh\n")
        ctx = self.context()
        with patch("subprocess.run", side_effect=AssertionError("禁止执行")):
            r = tools.call_tool(ctx, "Code", "inspect_script", {"script": "analysis.R"})
            python = tools.call_tool(ctx, "Code", "inspect_script", {"script": "helper.py"})
            shell = tools.call_tool(ctx, "Code", "inspect_script", {"script": "pipeline.sh"})
        self.assertTrue(r["ok"] and python["ok"] and shell["ok"])
        self.assertEqual([item["path"] for item in r["data"]["items"]], ["data.csv", "out.csv"])
        self.assertEqual([item["script"] for item in shell["data"]["items"]],
                         ["analysis.R", "helper.py", "next.sh"])
        self.assertFalse((self.root / "python.csv").exists())

    def test_python_and_shell_control_flow_remain_uncertain(self):
        python = scripts.parse_python('p = "old.csv"\nif flag:\n    p = unknown\nopen(p)\n')
        self.assertIsNone(python["files"][0]["path"])
        self.assertTrue(python["files"][0]["uncertain"])
        shell = scripts.parse_shell("if flag; then\n  Rscript branch.R\nfi\ncd unknown\nRscript later.R\n")
        self.assertTrue(shell["commands"][0]["uncertain"])
        self.assertIsNone(shell["commands"][1]["script"])
        self.assertTrue(shell["issues"])

    def test_history_only_records_calls_not_success(self):
        self.write(".Rhistory", 'source("analysis.R")\nsource(file="second.R", echo=TRUE)\n')
        result = jobs.list_runs(self.root)
        self.assertEqual(len(result["records"]), 2)
        self.assertEqual([r["run_status"] for r in result["records"]],
                         ["存在调用记录但未证实成功"] * 2)
        self.assertEqual([r["command"]["script"] for r in result["records"]],
                         ["analysis.R", "second.R"])
        self.assertFalse((self.root / "00-log/sacct.psv").exists())

    def test_no_logs_or_empty_log_directory_is_normal(self):
        self.write("analysis.R", 'read.csv("data.csv")\n')
        (self.root / "logs").mkdir()
        result = tools.call_tool(self.context(), "Run", "inspect_runs", {})
        self.assertTrue(result["ok"])
        self.assertEqual(result["data"]["records"], [])
        self.assertTrue(result["data"]["issues"])
        self.assertTrue(result["data"]["complete"])

    def test_existing_output_and_empty_stderr_do_not_prove_success(self):
        self.write("final.csv", "score\n1\n")
        self.write("run.out", "Rscript analysis.R\nOUTPUT=final.csv\nEND=finished\n")
        self.write("run.err", "")
        record = jobs.list_runs(self.root)["records"][0]
        self.assertEqual(record["run_status"], "存在调用记录但未证实成功")

    def test_failure_with_leftover_product_preserves_error_and_evidence(self):
        self.write("result.csv", "score\n1\n")
        self.write("run.log", "Rscript analysis.R\nOUTPUT=result.csv\n"
                   "Error in filter(x) : object 'score' not found\nExecution halted\nEXIT_CODE=1\n")
        record = jobs.list_runs(self.root)["records"][0]
        self.assertEqual(record["run_status"], "失败")
        self.assertEqual(record["files"]["output"]["path"], "result.csv")
        self.assertIn("score", record["errors"][0])
        self.assertIn({"file": "run.log", "line": 3}, record["evidence"])
        self.assertTrue(record["end"])

    def test_success_requires_exit_record_and_versions_are_separate(self):
        self.write("analysis.R", 'write.csv(x, "result.csv")\n')
        self.write("result.csv", "score\n1\n")
        self.successful_log()
        self.write("analysis.R", 'write.csv(changed, "result.csv")\n')
        record = jobs.list_runs(self.root)["records"][0]
        self.assertEqual(record["run_status"], "确认成功")
        self.assertEqual(record["version_status"], "已变化")
        self.assertEqual(record["output_status"], "一致")
        self.assertEqual(record["start"], "2026-01-01T10:00:00")

    def test_zero_exit_plus_error_or_nonzero_exit_is_conflict(self):
        for tail in ("Error: failed\nEXIT_CODE=0\n", "EXIT_CODE=0\nEXIT_CODE=1\n"):
            with self.subTest(tail=tail):
                record = job_logs.parse_run_records("python a.py\n" + tail, "terminal.txt")[0]
                self.assertEqual(record["run_status"], "证据冲突")

    def test_stderr_is_paired_only_with_unique_call(self):
        self.write("run.out", "python a.py\nEXIT_CODE=0\n")
        self.write("run.err", "KeyError: 'score'\n")
        records = jobs.list_runs(self.root)["records"]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["run_status"], "证据冲突")
        self.assertIn({"file": "run.err", "line": 1}, records[0]["evidence"])

    def test_ambiguous_stderr_cannot_mark_multiple_calls_successful(self):
        self.write("run.out", "python a.py\nEXIT_CODE=0\npython b.py\nEXIT_CODE=0\n")
        self.write("run.err", "Error: unassigned\n")
        records = jobs.list_runs(self.root)["records"]
        calls = [record for record in records if record["command"]]
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(record["run_status"] == "无法确认" for record in calls))

    def test_command_formats_include_rscript_source_python_and_bash(self):
        lines = ['$ Rscript --vanilla analysis.R', '> source("step.R")',
                 '+ python -u clean.py', 'bash pipeline.sh', "Rscript -e 'source(\"step.R\")'"]
        self.assertEqual([job_logs.command_hint(line)["script"] for line in lines],
                         ["analysis.R", "step.R", "clean.py", "pipeline.sh", "step.R"])

    def test_inspect_runs_is_run_only_and_cannot_read_source(self):
        self.write("analysis.R", "source('private.R')\n")
        for role in ("Manager", "Code", "Trace"):
            with patch("jobs.list_runs", side_effect=AssertionError("越权执行")):
                result = tools.call_tool(self.context(), role, "inspect_runs", {})
            self.assertFalse(result["ok"])
        result = tools.call_tool(self.context(), "Run", "inspect_runs", {"path": "analysis.R"})
        self.assertFalse(result["ok"])

    def test_run_audit_never_reads_hidden_files_or_source_text(self):
        self.write("analysis.R", "PRIVATE_CODE\n")
        self.write(".private/terminal.txt", "python hidden.py\n")
        self.write("terminal_01.txt", "Rscript analysis.R\n")
        original = project_files.text_lines
        def checked(root, name):
            self.assertFalse(name.endswith(".R"))
            self.assertNotIn(".private", name)
            return original(root, name)
        with patch("project_files.text_lines", side_effect=checked):
            result = jobs.list_runs(self.root)
        self.assertEqual(len(result["records"]), 1)

    def test_unknown_cwd_never_hashes_a_guessed_current_source(self):
        self.write("analysis.R", "x <- 1\n")
        self.write("run.log", "Rscript analysis.R\n"
                   f"{self.digest('analysis.R')}  analysis.R\nEXIT_CODE=0\n")
        with patch("versions.file_hash", side_effect=AssertionError("工作目录未知不能核验猜测路径")):
            record = jobs.list_runs(self.root)["records"][0]
        self.assertIn("工作目录未知", record["version_status"])

    def test_utf16_terminal_record_is_supported(self):
        path = self.root / "terminal.txt"
        path.write_bytes("Rscript analysis.R\nEXIT_CODE=1\n".encode("utf-16"))
        record = jobs.list_runs(self.root)["records"][0]
        self.assertEqual(record["run_status"], "失败")

    def test_cwd_and_output_cannot_escape_project(self):
        self.write("run.log", "CWD=../outside\nRscript analysis.R\nOUTPUT=../result.csv\nEXIT_CODE=0\n")
        with patch("versions.file_hash", side_effect=AssertionError("不应核验越界路径")):
            record = jobs.list_runs(self.root)["records"][0]
        self.assertIsNone(record["files"]["output"]["path"])
        self.assertIn("工作目录未知", record["version_status"])

    def test_same_output_from_different_versions_stays_ambiguous(self):
        self.write("analysis.R", "x <- 1\n")
        self.write("result.csv", "score\n1\n")
        self.successful_log("first.log")
        self.write("analysis.R", "x <- 2\n")
        self.successful_log("second.log")
        records = jobs.list_runs(self.root)["records"]
        self.assertEqual(len(records), 2)
        self.assertEqual(len({record["files"]["script"]["historical"] for record in records}), 2)
        graph = lineage.graph_from_records(records, [{"report": "report.md", "line": 3, "path": "result.csv"}])
        reference = [edge for edge in graph["edges"] if edge["relation"] == "引用"][0]
        self.assertEqual(reference["verification"], "多次写入，来源不唯一")
        self.assertEqual(len(reference["candidates"]), 2)

    def test_trace_uses_local_ledger_without_rescanning_or_parsing(self):
        self.write("analysis.R", 'write.csv(x, "result.csv")\n')
        self.write("result.csv", "score\n1\n")
        self.write("report.md", "[结果](result.csv)\n")
        self.successful_log()
        ctx = self.context()
        self.deliver(ctx, "Code", "inspect_script", {"script": "analysis.R"})
        self.deliver(ctx, "Run", "inspect_runs", {})
        with patch("jobs.list_jobs", side_effect=AssertionError("Trace 重扫 Slurm")), \
             patch("jobs.list_runs", side_effect=AssertionError("Trace 重扫日志")), \
             patch("scripts.parse_r", side_effect=AssertionError("Trace 重读 R")):
            result = tools.call_tool(ctx, "Trace", "trace_report", {"report": "report.md"})
        self.assertTrue(result["ok"], result["error"])
        self.assertEqual(result["data"]["references"][0]["verification"], "输出摘要一致")

    def test_report_separates_partial_design_and_actual_evidence(self):
        self.write("producer.R", 'write.csv(x, "middle.csv")\n')
        self.write("consumer.R", 'read.csv("middle.csv")\nsource("extra.R")\n')
        self.write(".Rhistory", 'source("consumer.R")\n')
        ctx = self.context()
        for script in ("consumer.R", "producer.R"):
            self.deliver(ctx, "Code", "inspect_script", {"script": script})
        self.deliver(ctx, "Run", "inspect_runs", {})
        sections = "\n".join(report.order_sections(ctx))
        self.assertIn("代码设计上的依赖顺序", sections)
        self.assertIn("有记录支持的实际执行顺序", sections)
        self.assertIn("producer.R → consumer.R", sections)
        self.assertIn("存在调用记录但未证实成功", sections)
        self.assertNotIn("· 确认成功", sections)
        self.assertIn(".Rhistory:1", sections)

    def test_impact_separates_verified_candidates_and_unknown(self):
        self.write("analysis.R", 'write.csv(x, "result.csv")\n')
        self.write("result.csv", "score\n1\n")
        self.write("report.md", "[结果](result.csv)\n")
        self.successful_log()
        self.write("analysis.R", 'write.csv(changed, "result.csv")\nwrite.csv(x, dynamic)\n')
        ctx = self.context()
        self.deliver(ctx, "Code", "inspect_script", {"script": "analysis.R"})
        self.deliver(ctx, "Run", "inspect_runs", {})
        tools.call_tool(ctx, "Trace", "trace_report", {"report": "report.md"})
        result = tools.call_tool(ctx, "Trace", "analyze_impact", {"script": "analysis.R"})
        self.assertTrue(result["ok"], result["error"])
        self.assertEqual(len(result["data"]["outputs"]), 1)
        self.assertEqual(len(result["data"]["reports"]), 1)
        self.assertTrue(any("动态" in gap for gap in result["data"]["unknown"]))

    def test_static_only_impact_is_candidate_not_verified(self):
        dependencies = [
            {"source_script": "a.R", "role": "输出", "path": "middle.csv", "line": 1},
            {"source_script": "b.R", "role": "输入", "path": "middle.csv", "line": 2},
            {"source_script": "b.R", "role": "输出", "path": "result.csv", "line": 3},
        ]
        graph = lineage.graph_from_records([], [
            {"report": "report.md", "line": 4, "path": "result.csv"}], dependencies)
        result = impact.analyze(graph, "a.R", True)
        self.assertEqual(result["outputs"], [])
        self.assertEqual(result["reports"], [])
        self.assertTrue(any(item["path"] == "report.md" for item in result["candidates"]))
        self.assertTrue(result["unknown"])

    def test_changed_sourced_script_affects_caller_as_candidate(self):
        dependencies = [
            {"source_script": "main.R", "role": "调用", "path": "helper.R", "line": 1},
            {"source_script": "main.R", "role": "输出", "path": "result.csv", "line": 2},
        ]
        graph = lineage.graph_from_records([], [
            {"report": "report.md", "line": 3, "path": "result.csv"}], dependencies)
        result = impact.analyze(graph, "helper.R", True)
        self.assertTrue(any(item["path"] == "report.md" for item in result["candidates"]))
        self.assertEqual(result["outputs"], [])

    def test_standard_stdout_and_stderr_names_are_paired(self):
        self.write("stdout", "bash pipeline.sh\nEXIT_CODE=0\n")
        self.write("stderr", "Error: pipeline failed\n")
        records = jobs.list_runs(self.root)["records"]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["run_status"], "证据冲突")

    def test_error_before_command_is_not_assigned_as_that_command_failure(self):
        self.write("terminal.txt", "Error: previous invocation unknown\npython a.py\nEXIT_CODE=0\n")
        records = jobs.list_runs(self.root)["records"]
        command = next(record for record in records if record["command"])
        self.assertEqual(command["run_status"], "无法确认")

    def test_duplicate_output_lines_do_not_invent_multiple_writers(self):
        self.write("analysis.R", "x <- 1\n")
        self.write("result.csv", "score\n1\n")
        self.successful_log()
        text = (self.root / "run.log").read_text(encoding="utf-8")
        self.write("run.log", text.replace("OUTPUT=result.csv\n", "OUTPUT=result.csv\nOUTPUT=result.csv\n"))
        records = jobs.list_runs(self.root)["records"]
        graph = lineage.graph_from_records(records, [
            {"report": "report.md", "line": 1, "path": "result.csv"}])
        reference = next(edge for edge in graph["edges"] if edge["relation"] == "引用")
        self.assertEqual(reference["verification"], "输出摘要一致")

    def test_error_after_explicit_end_is_not_assigned_to_finished_command(self):
        self.write("run.log", "python a.py\nEXIT_CODE=0\nEND=finished\nError: unknown later invocation\n")
        records = jobs.list_runs(self.root)["records"]
        command = next(record for record in records if record["command"])
        self.assertEqual(command["run_status"], "无法确认")
        self.assertEqual(command["errors"], [])

    def test_without_slurm_real_swarm_passes_r_and_runs_to_trace(self):
        self.write("analysis.R", 'write.csv(x, "result.csv")\n')
        self.write("result.csv", "score\n1\n")
        self.write("report.md", "[结果](result.csv)\n")
        self.successful_log()
        plan = iter([
            ("Manager", "transfer_to_code", {"question": "静态设计", "scope": "."}),
            ("Code", "inspect_script", {"script": "analysis.R"}),
            ("Code", "transfer_to_manager", None),
            ("Manager", "transfer_to_run", {"question": "实际运行", "scope": "."}),
            ("Run", "inspect_runs", {}),
            ("Run", "transfer_to_manager", None),
            ("Manager", "transfer_to_trace", {"question": "报告来源", "scope": "."}),
            ("Trace", "trace_report", {"report": "report.md"}),
            ("Trace", "transfer_to_manager", None),
            ("Manager", None, None),
        ])
        def decide(agent, history, ctx):
            role, name, args = next(plan)
            self.assertEqual(agent.name, role)
            if agent.name == "Trace":
                prepared = json.dumps(model_messages.prepare(history, ctx), ensure_ascii=False)
                self.assertIn("确认成功", prepared)
                self.assertIn("analysis.R", prepared)
            if name is None:
                return ChatCompletionMessage(role="assistant", content="静态设计和运行记录分别说明，报告引用已核验。")
            if args is None:
                ids = [key for obs in ctx["observations"][ctx["assignment_start"]:]
                       if obs["role"] == role for key in obs["result"]["evidence_ids"]]
                args = {"summary": "本岗交付", "evidence_ids": ids, "gaps": []}
            return name, args
        ctx = agent_loop.run(self.root, "设计顺序与报告来源", decide, steps=30)
        self.assertEqual(ctx["active_agent"], "Manager")
        self.assertEqual(ctx["handoffs_left"], 2)
        self.assertEqual(ctx["trace"][0]["records"][0]["data"]["references"][0]["verification"], "输出摘要一致")


if __name__ == "__main__":
    unittest.main()
