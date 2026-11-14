"""验证固定源提交检查、Gitee 发布和预检读取之间的关系。"""

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from urllib.error import HTTPError
from unittest.mock import MagicMock, patch

from code_review.gitee_ci import main, run_contract_ci
from code_review.git_input import InputError, resolve_commit
from code_review.platform_gate import gitee_ci_gate
from contract_fixture import create_contract_demo


class GiteeContractCITests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self._directory = Path(temporary.name)
        self._repo = self._directory / "demo"
        create_contract_demo(self._repo)
        self._pr = {
            "repository": "example/demo", "head_repository": "example/demo", "state": "open",
            "head_sha": resolve_commit(self._repo, "guarded-head"), "number": 5,
        }
        token = patch.dict("os.environ", {"GITEE_TOKEN": "offline-token", "DEEPSEEK_API_KEY": ""})
        token.start()
        self.addCleanup(token.stop)
    # setUp：构造有保护与无保护的真实 Git 快照，并设置离线测试令牌。

    @unittest.skipUnless(shutil.which("g++"), "需要 g++ 编译 C++ 契约样例")
    def test_cli_publishes_success_at_source_sha_and_gate_reads_it(self) -> None:
        (self._repo / "caller.cpp").write_text("invalid worktree source", encoding="utf-8")
        runs = []

        def api(request, *, timeout):
            response = MagicMock()
            response.__enter__.return_value.geturl.return_value = request.full_url
            if request.get_method() == "POST":
                self.assertEqual(request.full_url, "https://gitee.com/api/v5/repos/example/demo/check-runs")
                fields = json.loads(request.data)
                self.assertEqual(fields.pop("access_token"), "offline-token")
                self.assertEqual(fields["head_sha"], self._pr["head_sha"])
                self.assertEqual(fields["name"], "cpp-contract")
                self.assertEqual(fields["status"], "completed")
                self.assertEqual(fields["conclusion"], "success")
                runs.append({"id": 1, **fields})
                payload = runs[-1]
            else:
                self.assertIn(f"/commits/{self._pr['head_sha']}/check-runs?", request.full_url)
                self.assertIn("check_name=cpp-contract", request.full_url)
                payload = {"check_runs": runs, "total_count": len(runs)}
            response.__enter__.return_value.read.return_value = json.dumps(payload).encode("utf-8")
            return response
        # api：模拟 Gitee 写入与读取，对照同一个检查项和源提交。

        args = ["gitee_ci", "--repo", str(self._repo), "--gitee-pr", "5", "--reports-dir", str(self._directory)]
        stdout = StringIO()
        with patch("sys.argv", args), redirect_stdout(stdout), \
                patch("code_review.gitee_ci.load_gitee_pr", return_value=(str(self._repo), self._pr, "修改标签")), \
                patch("code_review.gitee_pr.urlopen", side_effect=api):
            self.assertEqual(main(), 0)
            self.assertEqual(gitee_ci_gate(self._pr, ["cpp-contract"])["status"], "passed")
        summary = json.loads(stdout.getvalue())
        self.assertEqual(summary["publication"], {"status": "published", "check_run_id": 1})
        report = Path(summary["report_path"]).read_text(encoding="utf-8")
        self.assertNotIn("offline-token", report)
        self.assertEqual(json.loads(report)["check_results"]["tests"]["head_sha"], self._pr["head_sha"])
    # test_cli_publishes_success_at_source_sha_and_gate_reads_it：真实编译固定源提交并通过模拟平台读回门禁证据。

    @unittest.skipUnless(shutil.which("g++"), "需要 g++ 编译 C++ 契约样例")
    def test_contract_failure_is_published_as_failure(self) -> None:
        pr = {**self._pr, "head_sha": resolve_commit(self._repo, "plain-head")}
        with patch("code_review.gitee_ci.post_commit_check_run", return_value=2) as publish:
            report = run_contract_ci(str(self._repo), pr, self._directory)
        self.assertEqual(report["checks"], {"build": "passed", "tests": "failed"})
        self.assertEqual(report["check_gate"]["status"], "blocked")
        self.assertEqual(report["publication"]["status"], "published")
        self.assertEqual(publish.call_args.args[:3], (pr, "cpp-contract", "failure"))
    # test_contract_failure_is_published_as_failure：契约失败会发布 failure，构建成功也不会放行。

    def test_api_failure_preserves_local_result(self) -> None:
        with patch("code_review.checks.shutil.which", return_value=None), \
                patch("code_review.gitee_pr.urlopen", side_effect=HTTPError("", 403, "", {}, None)):
            report = run_contract_ci(str(self._repo), self._pr, self._directory)
        saved = json.loads(Path(report["report_path"]).read_text(encoding="utf-8"))
        self.assertEqual(saved["checks"], {"build": "error", "tests": "not_run"})
        self.assertEqual(saved["publication"]["status"], "publish_failed")
        self.assertIn("HTTP 403", saved["publication"]["error"])
    # test_api_failure_preserves_local_result：发布被拒时保留真实检查状态与 HTTP 错误。

    def test_closed_or_fork_pr_stops_before_build(self) -> None:
        with patch("code_review.gitee_ci.run_contract_checks") as checks:
            for change in ({"state": "closed"}, {"head_repository": "fork/demo"}):
                with self.assertRaises(InputError):
                    run_contract_ci(str(self._repo), {**self._pr, **change}, self._directory)
        checks.assert_not_called()
    # test_closed_or_fork_pr_stops_before_build：拒绝已关闭或跨仓库的 PR。
