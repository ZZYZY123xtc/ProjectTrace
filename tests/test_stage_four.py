"""仓库样例回归：临时副本、真实只读工具和官方 Swarm；不执行样例脚本。"""
import csv
import hashlib
import http.client
import json
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from unittest.mock import patch

from openai.types.chat import ChatCompletionMessage
import agent_loop
import agent_state
import jobs
import lineage
import project_files
import report
import scanner
import tools
import ui
from test_stage_three import FakeSession


REPO = Path(__file__).resolve().parents[1]
EXAMPLES = REPO / "examples"


def sample_bytes(name):
    """只访问合成样例清单内的路径，不沿链接读取目录外文件。"""
    relative = PurePosixPath(name)
    if not relative.parts or relative.is_absolute() or ".." in relative.parts or relative.parts[0] not in {"non_slurm", "slurm"}:
        raise ValueError("样例路径不在两个固定项目中")
    return project_files.safe_path(EXAMPLES, name).read_bytes()


def scripted_provider(plan):
    """仅供测试：决策注入仍由官方 Swarm 执行工具和交接，不直接切换角色。"""
    pending = iter(plan)
    def decide(agent, history, ctx):
        role, name, args = next(pending)
        if agent.name != role:
            raise AssertionError(f"预期 {role}，实际 {agent.name}")
        if name is None:
            if ctx["trace"]:
                source = ctx["trace"][-1]["records"][0]["data"]["references"][0]
                return ChatCompletionMessage(role="assistant", content="报告写入候选：" + "、".join(source["candidates"]))
            run = ctx["runs"][-1]["records"][0]["data"]
            return ChatCompletionMessage(role="assistant", content=f"任务 {run['id']}：{run['run_status']}，产物存在不能证明成功")
        if args is None:
            ids = list(dict.fromkeys(key for observation in ctx["observations"][ctx["assignment_start"]:]
                                    if observation["role"] == role and observation["result"]["ok"]
                                    for key in observation["result"]["evidence_ids"]))
            args = {"summary": "提交本岗已取得材料", "evidence_ids": ids,
                    "gaps": [] if ids else ["没有可引用材料，需要补证"]}
        return name, args
    return decide


def failure_plan():
    return [
        ("Manager", "transfer_to_run", {"question": "任务失败原因", "scope": "."}),
        ("Run", "inspect_job", {"job_id": "73101"}),
        ("Run", "transfer_to_manager", None),
        ("Manager", None, None),
    ]


def source_plan():
    return [
        ("Manager", "transfer_to_code", {"question": "代码用途和版本", "scope": "."}),
        ("Code", "inspect_script", {"script": "00_scripts/02_filter.py"}),
        ("Code", "read_file", {"path": "versions/02_filter_v1.py"}),
        ("Code", "transfer_to_manager", None),
        ("Manager", "transfer_to_run", {"question": "周报相关执行记录", "scope": "."}),
        ("Run", "inspect_job", {"job_id": "73104"}),
        ("Run", "transfer_to_manager", None),
        ("Manager", "transfer_to_trace", {"question": "报告引用和变更影响", "scope": "."}),
        ("Trace", "trace_report", {"report": "03_report/weekly.md"}),
        ("Trace", "analyze_impact", {"script": "00_scripts/02_filter.py"}),
        ("Trace", "transfer_to_manager", None),
        ("Manager", None, None),
    ]


class StageFourTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name).resolve()
        self.output = self.folder / "reports"
        output_patch = patch.object(scanner, "OUTPUT", self.output)
        output_patch.start()
        self.addCleanup(output_patch.stop)
        network_patch = patch("model.configured", side_effect=AssertionError("样例测试不能调用真实模型"))
        network_patch.start()
        self.addCleanup(network_patch.stop)

    def copy_sample(self, name):
        """将固定合成项目复制到临时目录；不跟随样例中的重解析点。"""
        if name not in {"non_slurm", "slurm"}:
            raise ValueError("未知合成项目")
        source, target = EXAMPLES / name, self.folder / name
        target.mkdir()
        status = {}
        for file in project_files.walk(source, ".", False, status):
            destination = target / file.relative_to(source)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(file, destination)
        self.assertTrue(status["complete"])
        self.assertEqual(status["skipped"], 0)
        return target

    def deliver(self, ctx, role, name, args):
        result = tools.call_tool(ctx, role, name, args)
        self.assertTrue(result["ok"], result["error"])
        key = {"Code": "code", "Run": "runs"}[role]
        ctx[key].append({"summary": "测试交付", "evidence_ids": result["evidence_ids"],
                         "gaps": [], "records": [result]})
        return result["data"]

    def slurm_context(self, root, ids=("73104",)):
        ctx = agent_state.start(root, "合成溯源", "测试", 30)
        self.deliver(ctx, "Code", "inspect_script", {"script": "00_scripts/02_filter.py"})
        for job_id in ids:
            self.deliver(ctx, "Run", "inspect_job", {"job_id": job_id})
        return ctx

    def test_manifest_and_historical_hashes_match_fixture_bytes(self):
        manifest = json.loads((EXAMPLES / "manifest.json").read_text(encoding="utf-8"))
        actual = {file.relative_to(EXAMPLES).as_posix() for project in ("non_slurm", "slurm")
                  for file in (EXAMPLES / project).rglob("*") if file.is_file()}
        self.assertEqual(actual, set(manifest["files"]))
        for name, expected in manifest["files"].items():
            data = sample_bytes(name)
            self.assertNotIn(b"\r", data, name)
            self.assertEqual(hashlib.sha256(data).hexdigest(), expected, name)
            if name.endswith(".out") or name.endswith("terminal.txt"):
                for line in data.decode("utf-8").splitlines():
                    match = re.fullmatch(r"([a-f0-9]{64}) [ *](.+)", line)
                    if match:
                        source = manifest["historical"].get(name, {}).get(match[2], name.split("/")[0] + "/" + match[2])
                        self.assertEqual(hashlib.sha256(sample_bytes(source)).hexdigest(), match[1], source)

    def test_data_counts_match_each_historical_threshold(self):
        root = self.copy_sample("slurm")
        def rows(name):
            with (root / name).open(encoding="utf-8", newline="") as stream:
                return list(csv.DictReader(stream))
        self.assertEqual(len(rows("02_results/run_73101/selected.csv")), 0)
        original = rows("01_data/samples.csv")
        self.assertEqual(len(original), 12)
        for name, threshold, expected in [
                ("versions/selected_73102.csv", 2, 10),
                ("02_results/shared/selected.csv", 6, 6),
                ("02_results/run_73104/selected.csv", 4, 8)]:
            selected = [row for row in original if float(row["score"]) >= threshold]
            self.assertEqual(rows(name), selected)
            self.assertEqual(len(selected), expected)

    def test_samples_do_not_contain_expected_answers_or_sensitive_files(self):
        for project in ("non_slurm", "slurm"):
            for file in (EXAMPLES / project).rglob("*"):
                if not file.is_file():
                    continue
                relative = file.relative_to(EXAMPLES).as_posix()
                self.assertNotIn(file.name.lower(), {"readme.md", "manifest.json", "answers.json", "expected.json", ".env"})
                self.assertNotIn(file.suffix.lower(), {".pem", ".key", ".pfx", ".p12"})
                self.assertNotRegex(sample_bytes(relative).decode("utf-8"), r"[A-Za-z]:[\\/]|/(?:home|Users|share)/|PRIVATE KEY-----")

    def test_file_count_uses_only_manager_and_actual_total(self):
        root = self.copy_sample("non_slurm")
        def decide(agent, history, ctx):
            self.assertEqual(agent.name, "Manager")
            if not ctx["observations"]:
                return "search_files", {"extension": ".r"}
            data = ctx["observations"][-1]["result"]["data"]
            return ChatCompletionMessage(role="assistant", content=f"R 文件共 {data['total_matches']} 个。")
        ctx = agent_loop.run(root, "有哪些 R 文件？", decide)
        self.assertEqual(ctx["observations"][0]["result"]["data"]["total_matches"], 2)
        self.assertTrue(ctx["answer"].startswith("R 文件共 2 个"))
        self.assertEqual(ctx["task"], [])
        self.assertEqual(ctx["handoffs_left"], 8)

    def test_non_slurm_design_and_actual_execution_have_different_coverage(self):
        root = self.copy_sample("non_slurm")
        ctx = agent_state.start(root, "设计与实际顺序", "测试", 30)
        for script in ("scripts/01_prepare.R", "scripts/02_filter.py", "scripts/03_summary.R", "pipeline.sh"):
            self.deliver(ctx, "Code", "inspect_script", {"script": script})
        runs = self.deliver(ctx, "Run", "inspect_runs", {})
        self.assertEqual(len(runs["records"]), 2)
        states = {record["command"]["script"]: record["run_status"] for record in runs["records"]}
        self.assertEqual(states["scripts/01_prepare.R"], "确认成功")
        self.assertEqual(states["scripts/03_summary.R"], "存在调用记录但未证实成功")
        self.assertNotIn("scripts/02_filter.py", states)
        _, dependencies = lineage.delivered_records(ctx)
        relations = lineage.design_relations(dependencies)
        self.assertTrue(any(row["from"] == "scripts/01_prepare.R" and row["to"] == "scripts/02_filter.py" for row in relations))
        self.assertTrue(any(row["from"] == "scripts/02_filter.py" and row["to"] == "scripts/03_summary.R" for row in relations))
        self.assertTrue(any(item.get("expression") == "extra_script" and item.get("path") is None for item in dependencies))
        self.assertIn("不代表成功或完成顺序", "\n".join(report.order_sections(ctx)))
        self.assertFalse((root / "00-log/sacct.psv").exists())

    def test_no_logs_still_allows_static_code_investigation(self):
        root = self.copy_sample("non_slurm")
        (root / ".Rhistory").unlink()
        (root / "logs/terminal.txt").unlink()
        ctx = agent_state.start(root, "代码用途", "测试", 20)
        code = self.deliver(ctx, "Code", "inspect_script", {"script": "scripts/01_prepare.R"})
        runs = self.deliver(ctx, "Run", "inspect_runs", {})
        self.assertEqual([row["role"] for row in code["items"]], ["输入", "输出"])
        self.assertEqual(runs["records"], [])
        self.assertIn("实际执行顺序无法确认", "\n".join(report.order_sections(ctx)))

    def test_failed_job_keeps_output_but_never_becomes_verified_source(self):
        root = self.copy_sample("slurm")
        ctx = agent_state.start(root, "失败原因", "测试", 20)
        data = self.deliver(ctx, "Run", "inspect_job", {"job_id": "73101"})
        self.assertEqual(data["run_status"], "失败")
        self.assertEqual(data["symbol"], "score")
        self.assertEqual(data["output_status"], "一致")
        self.assertTrue(any(source["file"] == "00-log/73101.err" and source["line"] == 4 for source in ctx["evidence"].values()))
        graph = lineage.graph_from_records([data["record"]], [
            {"report": "03_report/check.md", "line": 3, "path": "02_results/run_73101/selected.csv"}])
        reference = next(edge for edge in graph["edges"] if edge["relation"] == "引用")
        self.assertEqual(reference["verification"], "来源未核验")

    def test_weekly_reference_and_impact_use_historical_version(self):
        root = self.copy_sample("slurm")
        ctx = self.slurm_context(root)
        run = ctx["runs"][0]["records"][0]["data"]
        self.assertEqual(run["counts"], ("12", "8", "4"))
        self.assertEqual(run["version_status"], "已变化")
        self.assertEqual(run["output_status"], "一致")
        result = tools.call_tool(ctx, "Trace", "trace_report", {"report": "03_report/weekly.md"})
        self.assertTrue(result["ok"], result["error"])
        reference = result["data"]["references"][0]
        self.assertEqual(reference["candidates"], ["job:73104"])
        self.assertEqual(reference["line"], 3)
        self.assertEqual(reference["verification"], "输出摘要一致")
        with patch("jobs.list_jobs", side_effect=AssertionError("Trace 不能重扫日志")):
            result = tools.call_tool(ctx, "Trace", "analyze_impact", {"script": "00_scripts/02_filter.py"})
        self.assertTrue(result["ok"], result["error"])
        self.assertEqual(len(result["data"]["outputs"]), 1)
        self.assertEqual(result["data"]["reports"][0]["line"], 3)
        self.assertTrue(any(node["historical"] == hashlib.sha256(sample_bytes("slurm/versions/02_filter_v1.py")).hexdigest()
                            for node in result["data"]["versions"].values()))

    def test_same_basename_and_overwritten_path_do_not_override_weekly_source(self):
        root = self.copy_sample("slurm")
        ctx = self.slurm_context(root, ("73101", "73102", "73103", "73104"))
        weekly = tools.call_tool(ctx, "Trace", "trace_report", {"report": "03_report/weekly.md"})
        ambiguous = tools.call_tool(ctx, "Trace", "trace_report", {"report": "03_report/ambiguous.md"})
        self.assertEqual(weekly["data"]["references"][0]["candidates"], ["job:73104"])
        reference = ambiguous["data"]["references"][0]
        self.assertEqual(set(reference["candidates"]), {"job:73102", "job:73103"})
        self.assertEqual(reference["verification"], "多次写入，来源不唯一")
        impact = tools.call_tool(ctx, "Trace", "analyze_impact", {"script": "00_scripts/02_filter.py", "preview": True})
        self.assertTrue(impact["ok"], impact["error"])
        self.assertTrue(any(row["path"] == "03_report/ambiguous.md" for row in impact["data"]["candidates"]))
        self.assertTrue(any("多次写入" in issue for issue in impact["data"]["unknown"]))

    def test_changing_copy_does_not_change_historical_success_or_original(self):
        root = self.copy_sample("slurm")
        before = jobs.list_jobs(root)
        self.assertEqual(next(row for row in before if row["id"] == "73103")["version_status"], "一致")
        target = root / "00_scripts/02_filter.py"
        target.write_bytes(target.read_bytes() + b"\n# synthetic local change\n")
        after = next(row for row in jobs.list_jobs(root) if row["id"] == "73103")
        self.assertEqual(after["run_status"], "调度成功")
        self.assertEqual(after["version_status"], "已变化")
        self.assertEqual(after["output_status"], "一致")
        manifest = json.loads((EXAMPLES / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(hashlib.sha256(sample_bytes("slurm/00_scripts/02_filter.py")).hexdigest(),
                         manifest["files"]["slurm/00_scripts/02_filter.py"])

    def test_real_sample_permissions_deny_before_business_execution(self):
        root = self.copy_sample("slurm")
        ctx = agent_state.start(root, "权限", "测试", 20)
        for role, name, args in [
                ("Code", "read_file", {"path": "00-log/73101.err"}),
                ("Run", "read_file", {"path": "00_scripts/02_filter.py"}),
                ("Manager", "inspect_job", {"job_id": "73101"}),
                ("Trace", "inspect_runs", {})]:
            with self.subTest(role=role), patch("jobs.list_jobs", side_effect=AssertionError("越权业务执行")), \
                 patch("jobs.list_runs", side_effect=AssertionError("越权业务执行")), \
                 patch("project_files.read_page", side_effect=AssertionError("越权正文读取")):
                self.assertFalse(tools.call_tool(ctx, role, name, args)["ok"])
        self.assertEqual(ctx["evidence"], {})

    def test_production_code_does_not_route_by_example_question_or_id(self):
        for name in ("agent_loop.py", "agents.py", "tools.py", "tool_actions.py", "jobs.py",
                     "job_logs.py", "scripts.py", "lineage.py", "impact.py", "model.py", "ui.py"):
            text = (REPO / name).read_text(encoding="utf-8")
            for marker in ("73101", "73104", "周报里的 8 个样本", "examples/slurm", "examples/non_slurm"):
                self.assertNotIn(marker, text, name)

    def test_example_questions_travel_through_real_swarm(self):
        root = self.copy_sample("slurm")
        events = []
        with patch("subprocess.run", side_effect=AssertionError("不能执行样例脚本")):
            failure = agent_loop.run(root, "任务 73101 为什么失败？", scripted_provider(failure_plan()))
            source = agent_loop.run(root, "周报里的 8 个样本来自哪里？", scripted_provider(source_plan()), on_event=events.append)
        self.assertEqual(failure["runs"][0]["records"][0]["data"]["run_status"], "失败")
        self.assertEqual(source["trace"][0]["records"][0]["data"]["references"][0]["candidates"], ["job:73104"])
        pairs = [(event["role"], event["target"]) for event in events if event["action"] == "handoff"]
        self.assertEqual(pairs, [("Manager", "Code"), ("Code", "Manager"), ("Manager", "Run"),
                                 ("Run", "Manager"), ("Manager", "Trace"), ("Trace", "Manager")])
        self.assertEqual(source["active_agent"], "Manager")

    def test_concurrent_http_streams_on_fixture_keep_evidence_separate(self):
        root = self.copy_sample("slurm")
        barrier = threading.Barrier(2)
        def factory(root, question, on_event):
            provider = scripted_provider(failure_plan() if question == "失败" else source_plan())
            first = True
            def choose(agent, history, ctx):
                nonlocal first
                if first:
                    first = False
                    barrier.wait(4)
                return provider(agent, history, ctx)
            return FakeSession(choose, on_event), question
        app = ui.server(root, 0, True, factory)
        thread = threading.Thread(target=app.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        def close():
            app.shutdown()
            app.server_close()
            thread.join(3)
        self.addCleanup(close)
        results, errors = {}, []
        def ask(question):
            connection = http.client.HTTPConnection("127.0.0.1", app.server_port, timeout=6)
            try:
                body = json.dumps({"question": question, "confirmed": True}).encode()
                connection.request("POST", "/ask/stream", body,
                                   {"Content-Type": "application/json", "Origin": "http://" + app.host})
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                results[question] = [json.loads(line) for line in response.read().splitlines()]
            except Exception as error:
                errors.append(error)
            finally:
                connection.close()
        clients = [threading.Thread(target=ask, args=(question,)) for question in ("失败", "溯源")]
        for client in clients:
            client.start()
        for client in clients:
            client.join(8)
        self.assertFalse(errors, errors)
        self.assertEqual(set(results), {"失败", "溯源"})
        for events in results.values():
            self.assertEqual([event["seq"] for event in events], list(range(1, len(events) + 1)))
            self.assertEqual(events[-1]["action"], "result")
        failed_sources = json.dumps(results["失败"][-1]["result"]["record"]["evidence"])
        report_sources = json.dumps(results["溯源"][-1]["result"]["record"]["evidence"])
        self.assertIn("73101.err", failed_sources)
        self.assertNotIn("73104.out", failed_sources)
        self.assertIn("73104.out", report_sources)
        self.assertNotIn("73101.err", report_sources)
        self.assertEqual(len(list(self.output.glob("agents_*.json"))), 2)

    def test_node_fixture_and_publish_checks(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("未安装 Node；Python 样例事实测试仍可独立运行")
        result = subprocess.run([node, "--test", str(Path(__file__).with_name("test_examples.cjs")),
                                 str(Path(__file__).with_name("test_git_command.cjs"))],
                                capture_output=True, text=True, encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        if "GIT_UNAVAILABLE:" in result.stdout + result.stderr:
            self.skipTest("素材检查已运行；Git 不可用，两项 Git 发布检查未验证。请在能调用 Git 的终端补查")

    def test_missing_git_is_reported_as_unverified_not_passed(self):
        result = SimpleNamespace(returncode=0, stdout="GIT_UNAVAILABLE: missing", stderr="")
        with patch("shutil.which", return_value="synthetic-node"), patch("subprocess.run", return_value=result):
            with self.assertRaises(unittest.SkipTest):
                self.test_node_fixture_and_publish_checks()

    def test_node_failure_is_not_hidden_by_missing_git_notice(self):
        result = SimpleNamespace(returncode=1, stdout="GIT_UNAVAILABLE: missing", stderr="synthetic failure")
        with patch("shutil.which", return_value="synthetic-node"), patch("subprocess.run", return_value=result):
            with self.assertRaises(AssertionError):
                self.test_node_fixture_and_publish_checks()


if __name__ == "__main__":
    unittest.main()
