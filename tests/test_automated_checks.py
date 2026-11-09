"""验证固定版本的构建、测试和自动检查门禁。"""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from code_review.__main__ import main
from code_review.checks import _run_command, evaluate_check_gate, run_contract_checks
from code_review.git_input import resolve_commit
from contract_fixture import CHANGE_INTENT, create_contract_demo
from test_parallel_review import response

try:
    from code_review.review_graph import build_review_graph
except ModuleNotFoundError as exc:
    if exc.name not in {"langgraph", "langchain_deepseek"}:
        raise
    build_review_graph = None


class AutomatedChecksTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        """创建用于检查的真实成对 Git 样例。"""
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls._root = Path(temporary.name)
        cls._repo = cls._root / "contract"
        create_contract_demo(cls._repo)
    # setUpClass：准备可重放的固定提交和独立报告目录。

    def _invoke(self, *args: str) -> tuple[int, dict]:
        """运行实际 CLI 入口，捕获状态和报告摘要。"""
        argv = ["code_review", "--repo", str(self._repo), "--reports-dir", str(self._root / "reports"), *args]
        output = io.StringIO()
        with patch("sys.argv", argv), redirect_stdout(output), redirect_stderr(io.StringIO()):
            code = main()
        return code, json.loads(output.getvalue())
    # _invoke：检查命令行退出码与结构化输出。

    def test_gate_blocks_missing_stale_and_unsuccessful_results(self) -> None:
        """必需检查的结果和退出码必须与 head 一致。"""
        passed = {"head_sha": "head", "status": "passed", "exit_code": 0}
        self.assertEqual(evaluate_check_gate("head", {"build": passed, "tests": passed})["status"], "passed")
        cases = (
            (None, "missing"),
            ({**passed, "head_sha": "previous"}, "head_mismatch"),
            ({**passed, "status": "not_run", "exit_code": None}, "not_run"),
            ({**passed, "status": "failed", "exit_code": 1}, "failed"),
            ({**passed, "exit_code": 1}, "invalid_exit_code"),
        )
        for result, reason in cases:
            with self.subTest(reason=reason):
                results = {"build": passed}
                if result is not None:
                    results["tests"] = result
                gate = evaluate_check_gate("head", results)
                self.assertEqual(gate["status"], "blocked")
                self.assertEqual(gate["blockers"], [{"check": "tests", "reason": reason}])
    # test_gate_blocks_missing_stale_and_unsuccessful_results：验证自动检查门禁依据版本和真实退出码。

    @unittest.skipUnless(shutil.which("g++"), "需要 g++ 和 GNU 兼容链接器")
    def test_real_cli_runs_checks_for_frozen_head_without_model(self) -> None:
        """工作区被改坏后，两组固定提交仍各自得到正确检查结果。"""
        caller = self._repo / "caller.cpp"
        original = caller.read_bytes()
        self.addCleanup(caller.write_bytes, original)
        caller.write_text("#error working tree must not be compiled\n", encoding="utf-8")
        for head, expected, exit_code in (("guarded-head", "passed", 0), ("plain-head", "blocked", 3)):
            with self.subTest(head=head), patch.dict("os.environ", {"DEEPSEEK_API_KEY": ""}):
                code, result = self._invoke("--head", head, "--run-checks", "contract")
                self.assertEqual(code, exit_code)
                self.assertEqual(result["status"], expected)
                self.assertEqual(result["head_sha"], resolve_commit(self._repo, head))
                self.assertEqual(result["checks"]["build"], "passed")
                tests = result["check_results"]["tests"]
                self.assertEqual(tests["head_sha"], result["head_sha"])
                self.assertEqual(tests["exit_code"], int(expected == "blocked"))
                expected_log = "contract checks passed" if expected == "passed" else "passed nullptr to strlen"
                self.assertIn(expected_log, tests["output"])
                report = Path(result["report_paths"]["json"])
                self.assertEqual(json.loads(report.read_text(encoding="utf-8")), result)
    # test_real_cli_runs_checks_for_frozen_head_without_model：真实执行构建和测试，核对退出码、日志及版本。

    @unittest.skipUnless(shutil.which("g++"), "需要 g++ 和 GNU 兼容链接器")
    def test_failed_build_keeps_tests_not_run(self) -> None:
        """固定提交内的编译错误会阻塞并跳过运行测试。"""
        repo = self._root / "broken"
        create_contract_demo(repo)
        (repo / "caller.cpp").write_text("#error intentional build failure\n", encoding="utf-8")
        subprocess.run([
            "git", "-C", str(repo), "-c", "user.name=Check Test", "-c", "user.email=check@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-am", "Break the fixture build",
        ], check=True, capture_output=True)
        result = run_contract_checks({"repo": str(repo), "head_sha": resolve_commit(repo, "HEAD")})
        self.assertEqual(result["checks"], {"build": "failed", "tests": "not_run"})
        self.assertEqual(result["check_gate"]["status"], "blocked")
        self.assertIn("intentional build failure", result["check_results"]["build"]["output"])
        self.assertIsNone(result["check_results"]["tests"]["exit_code"])
    # test_failed_build_keeps_tests_not_run：验证真实构建错误和测试未执行的区别。

    def test_missing_compiler_and_timeout_are_recorded(self) -> None:
        """工具不可用和命令超时均保留可诊断状态。"""
        with patch("code_review.checks.shutil.which", return_value=None):
            result = run_contract_checks({"repo": str(self._repo), "head_sha": resolve_commit(self._repo, "plain-head")})
        self.assertEqual(result["checks"], {"build": "error", "tests": "not_run"})
        self.assertEqual(result["check_gate"]["status"], "blocked")
        with patch("code_review.checks.subprocess.run", side_effect=subprocess.TimeoutExpired(["example"], 1)):
            check = _run_command(["example"], self._root, "head", timeout=1)
        self.assertEqual(check["status"], "timeout")
        self.assertIsNone(check["exit_code"])
    # test_missing_compiler_and_timeout_are_recorded：确保启动异常和超时无法被判为通过。

    @unittest.skipIf(build_review_graph is None or shutil.which("g++") is None, "需要图依赖和 g++")
    def test_pipeline_reports_and_returns_blocked_check_gate(self) -> None:
        """主图写出检查证据，检查失败时 CLI 返回非零。"""
        def complete(messages, tools=None):
            """为两路发现返回零候选，并让补查产生空计划。"""
            if tools:
                return response()
            return {**response(), "raw_response": json.dumps({"queries": [], "reason": "离线流程验证"})}
        # complete：用人工模型结果验证主图完成后的独立检查门禁。

        client = Mock(model_name="offline", complete=Mock(side_effect=complete))
        with patch.dict("os.environ", {"DEEPSEEK_API_KEY": "OFFLINE_SECRET"}), \
                patch("code_review.model.DeepSeekReviewer", return_value=client):
            code, summary = self._invoke("--base", "plain-base", "--head", "plain-head", "--intent", CHANGE_INTENT,
                                         "--review-pipeline", "--checks-profile", "contract")
        self.assertEqual(code, 3)
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(summary["check_gate"]["status"], "blocked")
        self.assertEqual(summary["review_gate"]["blockers"], [
            {"source": "automated_checks", "check": "tests", "reason": "failed"},
        ])
        self.assertEqual(summary["checks"]["independent_review"], "not_run")
        saved = json.loads(Path(summary["report_paths"]["json"]).read_text(encoding="utf-8"))
        self.assertEqual(saved["check_results"], summary["check_results"])
        self.assertEqual(saved["check_gate"]["head_sha"], saved["head_sha"])
        markdown = Path(summary["report_paths"]["markdown"]).read_text(encoding="utf-8")
        self.assertIn("自动检查门禁　`blocked`", markdown)
        self.assertEqual(summary["model_attempts"], 3)
    # test_pipeline_reports_and_returns_blocked_check_gate：验证主图接线、报告保存和阻塞退出码。


class ConfiguredChecksTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self._root = Path(temporary.name)
        self._repo = self._root / "another-project"
        self._repo.mkdir()
        (self._repo / "src").mkdir()
        (self._repo / "src" / "answer.cpp").write_text("int main() { return 0; }\n", encoding="utf-8")
        (self._repo / ".gitattributes").write_text("src/answer.cpp export-ignore\n", encoding="utf-8")
        for args in (
            ("init",),
            ("add", "."),
            ("-c", "user.name=Check Test", "-c", "user.email=check@example.invalid",
             "-c", "commit.gpgsign=false", "commit", "-m", "Add a standalone C++ project"),
        ):
            subprocess.run(["git", "-C", str(self._repo), *args], check=True, capture_output=True)
        self._config = self._root / "local-checks.json"
    # setUp：准备具有独立目录结构的 Git 仓库和外部检查配置路径。

    def _invoke(self, config: dict, *args: str) -> tuple[int, dict]:
        self._config.write_text(json.dumps(config), encoding="utf-8")
        argv = ["code_review", "--repo", str(self._repo), "--head", "HEAD", "--checks-config", str(self._config),
                "--reports-dir", str(self._root / "reports"), *args]
        output = io.StringIO()
        with patch("sys.argv", argv), redirect_stdout(output), redirect_stderr(io.StringIO()):
            code = main()
        return code, json.loads(output.getvalue())
    # _invoke：通过正常 CLI 提交配置，捕获运行退出码与摘要。

    def test_invalid_config_does_not_start_checks(self) -> None:
        self._config.write_text('{"build": ["g++ src/answer.cpp"], "tests": [["./answer"]]}', encoding="utf-8")
        error = io.StringIO()
        with patch("sys.argv", ["code_review", "--repo", str(self._repo), "--head", "HEAD",
                                "--reports-dir", str(self._root / "reports"), "--run-checks",
                                "--checks-config", str(self._config)]), redirect_stderr(error):
            self.assertEqual(main(), 2)
        self.assertIn("参数列表", error.getvalue())
        self.assertFalse((self._root / "reports").exists())
    # test_invalid_config_does_not_start_checks：拒绝把 shell 字符串当作参数列表，且不开始检查。

    @unittest.skipUnless(shutil.which("g++"), "需要 g++")
    def test_independent_cli_builds_and_tests_another_cpp_project(self) -> None:
        (self._repo / "src" / "answer.cpp").write_text("#error dirty worktree\n", encoding="utf-8")
        (self._repo / "local-only").touch()
        config = {
            "build": [
                [sys.executable, "-c", "from pathlib import Path; assert not Path('local-only').exists(); Path('build').mkdir()"],
                ["g++", "src/answer.cpp", "-o", "build/answer.exe"],
            ],
            "tests": [["./build/answer.exe"]],
        }
        code, report = self._invoke(config, "--run-checks")
        self.assertEqual(code, 0)
        self.assertEqual(report["head_sha"], resolve_commit(self._repo, "HEAD"))
        self.assertEqual(report["check_gate"]["status"], "passed")
        self.assertEqual([step["exit_code"] for step in report["check_results"]["build"]["steps"]], [0, 0])
        self.assertEqual(report["check_results"]["tests"]["exit_code"], 0)
        self.assertEqual(report["checks_config"]["path"], str(self._config))
    # test_independent_cli_builds_and_tests_another_cpp_project：真实编译独立仓库并运行产物，确认只使用固定提交。

    @unittest.skipIf(build_review_graph is None, "需要图依赖")
    def test_configured_pipeline_reports_failed_second_build_step(self) -> None:
        config = {
            "build": [[sys.executable, "-c", "print('first step')"],
                      [sys.executable, "-c", "raise SystemExit(7)"]],
            "tests": [[sys.executable, "-c", "print('must not run')"]],
        }
        client = Mock(model_name="offline")
        with patch.dict("os.environ", {"DEEPSEEK_API_KEY": "OFFLINE_SECRET"}), \
                patch("code_review.model.DeepSeekReviewer", return_value=client):
            code, summary = self._invoke(config, "--review-pipeline", "--base", "HEAD", "--intent", "验证门禁")
        self.assertEqual(code, 3)
        self.assertEqual(summary["checks"]["tests"], "not_run")
        self.assertEqual(summary["check_gate"]["status"], "blocked")
        self.assertEqual(summary["review_gate"]["status"], "blocked")
        self.assertEqual(summary["review_gate"]["components"]["ordinary_review"], "not_applicable")
        saved = json.loads(Path(summary["report_paths"]["json"]).read_text(encoding="utf-8"))
        self.assertEqual(saved["checks_config"], summary["checks_config"])
        self.assertEqual([step["exit_code"] for step in saved["check_results"]["build"]["steps"]], [0, 7])
        self.assertIn("first step", saved["check_results"]["build"]["steps"][0]["output"])
        client.complete.assert_not_called()
    # test_configured_pipeline_reports_failed_second_build_step：验证主图保留中间证据并在构建失败时阻塞。
