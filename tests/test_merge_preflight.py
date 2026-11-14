"""用真实 Git 和检查命令验证 Gitee PR 合并预检。"""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from code_review.__main__ import main
from code_review.checks import load_check_config, run_configured_checks
from code_review.gitee_pr import _request_pr_api
from code_review.git_input import InputError, run_git


class MergePreflightTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self._root = Path(temporary.name).resolve()
        self._repo = self._root / "repo"
        self._repo.mkdir()
        self._git("init", "--template=")
        self._git("remote", "add", "origin", "https://gitee.com/example/preflight.git")
        for name in ("source", "target"):
            (self._repo / f"{name}.txt").write_text("base\n", encoding="utf-8")
        self._git("add", "--", "source.txt", "target.txt")
        self._git("commit", "-m", "Set up shared base")
        self._base = self._git("rev-parse", "HEAD")
    # setUp：创建独立仓库和两条可分别演化的源码输入。

    def _git(self, *args: str) -> str:
        return subprocess.run([
            "git", "-C", str(self._repo), "-c", "user.name=Merge Test", "-c", "user.email=merge@example.invalid",
            "-c", "commit.gpgsign=false", *args,
        ], check=True, capture_output=True).stdout.decode("utf-8").strip()
    # _git：对临时仓库执行真实 Git 命令并读取输出。

    def _commit(self, branch: str, parent: str, filename: str, value: str) -> str:
        self._git("checkout", "-B", branch, parent)
        (self._repo / filename).write_text(value + "\n", encoding="utf-8")
        self._git("add", "--", filename)
        self._git("commit", "-m", f"Change {filename} to {value}")
        return self._git("rev-parse", "HEAD")
    # _commit：在指定父提交上创建一个分支版本。

    def _checks(self, build: str, tests: str = "print('tests passed')") -> str:
        path = self._root / "checks.json"
        path.write_text(json.dumps({"build": [[sys.executable, "-c", build]],
                                    "tests": [[sys.executable, "-c", tests]]}), encoding="utf-8")
        return str(path)
    # _checks：生成可跨平台执行的真实构建和测试命令。

    def _payload(self, target: str, source: str, state: str = "open") -> dict:
        return {"number": 3, "title": "变更组合版本", "state": state,
                "base": {"ref": "target", "sha": target, "repo": {"full_name": "example/preflight"}},
                "head": {"ref": "source", "sha": source, "repo": {"full_name": "example/preflight"}}}
    # _payload：用指定版本构造 Gitee API 的 PR 元数据。

    def _invoke(self, original: dict, config: str, *, latest: dict | None = None,
                flags: tuple[str, ...] = ()) -> tuple[int, dict, int]:
        argv = ["code_review", "--repo", str(self._repo), "--gitee-pr", "3", "--merge-preflight",
                "--checks-config", config, "--reports-dir", str(self._root / "reports"), *flags]
        output = io.StringIO()
        with patch("sys.argv", argv), patch("code_review.gitee_pr._read_pr", side_effect=[original, latest or original]) as api, \
                patch("code_review.__main__._make_model_client", side_effect=AssertionError("预检无需模型")), \
                redirect_stdout(output), redirect_stderr(io.StringIO()):
            code = main()
        report = json.loads(output.getvalue())
        self.assertEqual(json.loads(Path(report["report_paths"]["json"]).read_text(encoding="utf-8")), report)
        return code, report, api.call_count
    # _invoke：走真实 CLI、Git 与检查命令，只替换 Gitee API 响应。

    def test_clean_merge_checks_both_changes_on_the_same_preview(self) -> None:
        target = self._commit("target", self._base, "target.txt", "target-new")
        source = self._commit("source", self._base, "source.txt", "source-new")
        (self._repo / "source.txt").write_text("dirty\n", encoding="utf-8")
        config = self._checks("from pathlib import Path; assert Path('source.txt').read_text().strip() == 'source-new' "
                              "and Path('target.txt').read_text().strip() == 'target-new'")
        code, result, calls = self._invoke(self._payload(target, source), config)
        self.assertEqual((code, calls, result["status"]), (0, 2, "passed"))
        preview = result["merge_preview"]
        head = preview["commit_sha"]
        self.assertEqual(self._git("show", "-s", "--format=%P", head).split(), [target, source])
        self.assertEqual(self._git("rev-parse", preview["local_ref"]), head)
        self.assertEqual(self._git("rev-parse", f"{head}^{{tree}}"), preview["tree_sha"])
        self.assertEqual(result["merge_gate"], {"status": "passed", "source_sha": source, "target_sha": target,
                                                "preview_sha": head, "blockers": []})
        self.assertEqual({item["head_sha"] for item in result["check_results"].values()}, {head})
        self.assertEqual(self._git("rev-parse", "target"), target)
        self.assertEqual(self._git("rev-parse", "HEAD"), source)
        self.assertEqual((self._repo / "source.txt").read_text(encoding="utf-8"), "dirty\n")
        self.assertEqual(self._git("worktree", "list", "--porcelain").count("worktree "), 1)
    # test_clean_merge_checks_both_changes_on_the_same_preview：核对组合内容、父提交、检查哈希和工作区隔离。

    def test_branches_pass_alone_but_combined_build_is_blocked(self) -> None:
        target = self._commit("target", self._base, "target.txt", "incompatible")
        source = self._commit("source", self._base, "source.txt", "incompatible")
        config = self._checks("from pathlib import Path; assert not all(Path(name).read_text().strip() == 'incompatible' "
                              "for name in ('source.txt', 'target.txt')), 'combined versions incompatible'")
        for head in (target, source):
            individual = run_configured_checks({"repo": str(self._repo), "head_sha": head}, config=load_check_config(config))
            self.assertEqual(individual["check_gate"]["status"], "passed")
        code, result, _ = self._invoke(self._payload(target, source), config)
        self.assertEqual((code, result["status"], result["merge_preview"]["status"]), (3, "blocked", "merged"))
        self.assertEqual(result["checks"], {"build": "failed", "tests": "not_run"})
        self.assertIn("combined versions incompatible", result["check_results"]["build"]["output"])
    # test_branches_pass_alone_but_combined_build_is_blocked：验证两边单独通过无法替代组合版本检查。

    def test_conflicting_merge_reports_files_and_skips_checks(self) -> None:
        target = self._commit("target", self._base, "source.txt", "target-edit")
        source = self._commit("source", self._base, "source.txt", "source-edit")
        code, result, calls = self._invoke(self._payload(target, source), self._checks("raise AssertionError()"))
        self.assertEqual((code, calls), (3, 1))
        self.assertEqual(result["merge_preview"], {"status": "conflict", "conflicting_files": ["source.txt"]})
        self.assertEqual(result["checks"], {"build": "not_run", "tests": "not_run"})
        self.assertIsNone(result["merge_gate"]["preview_sha"])
        self.assertEqual(self._git("worktree", "list", "--porcelain").count("worktree "), 1)
    # test_conflicting_merge_reports_files_and_skips_checks：保留冲突文件并清理临时工作区。

    def test_successful_checks_are_stale_when_target_advances(self) -> None:
        target = self._commit("target", self._base, "target.txt", "target-v1")
        source = self._commit("source", self._base, "source.txt", "source-new")
        newer = self._commit("target", target, "target.txt", "target-v2")
        code, result, calls = self._invoke(self._payload(target, source), self._checks("print('build passed')"),
                                          latest=self._payload(newer, source))
        self.assertEqual((code, calls, result["status"]), (3, 2, "blocked"))
        self.assertEqual(result["checks"], {"build": "passed", "tests": "passed"})
        self.assertEqual(result["version_check"], {"status": "changed", "changed": {
            "target_sha": {"checked": target, "current": newer},
        }})
    # test_successful_checks_are_stale_when_target_advances：版本变化后旧组合的通过结果失效。

    def test_source_already_in_target_uses_target_tree(self) -> None:
        source = self._commit("source", self._base, "source.txt", "source-new")
        target = self._commit("target", source, "target.txt", "target-new")
        code, result, _ = self._invoke(self._payload(target, source), self._checks("print('build passed')"))
        self.assertEqual((code, result["merge_preview"]["status"]), (0, "already_up_to_date"))
        self.assertEqual(result["merge_preview"]["commit_sha"], target)
        self.assertEqual(result["check_gate"]["head_sha"], target)
    # test_source_already_in_target_uses_target_tree：目标已包含源提交时直接检查目标树。

    def _policy(self, *, high_risk: bool = False) -> str:
        path = self._root / "risk-policy.json"
        path.write_text(json.dumps({
            "low_risk_paths": [], "sensitive_paths": ["source.txt"],
            "high_risk_paths": ["source.txt"] if high_risk else ["target.txt"],
            "trusted_authors": ["Maintainer"], "reviewers": ["Alice", "Bob"],
        }), encoding="utf-8")
        return str(path)
    # _policy：准备风险策略，区分 PR 改动与目标分支独立改动。

    def _platform_payload(self, target: str, source: str, *, ready: bool = True) -> dict:
        return {**self._payload(target, source), "user": {"login": "Maintainer"},
                "can_merge_check": ready, "mergeable": True,
                "assignees": [{"login": "Alice", "accept": True}],
                "testers": [{"login": "Bob", "accept": ready}]}
    # _platform_payload：模拟 Gitee 当前的作者、原生审查和准入字段。

    def _platform_api(self, runs: dict[str, list], comments: list[dict]) -> Mock:
        def request(path: str, *, response_type: type = dict):
            url = urlsplit(path)
            query = parse_qs(url.query)
            if url.path.endswith("/check-runs"):
                items = runs.get(query["check_name"][0], [])
                self.assertEqual(query["filter"], ["all"])
                return {"check_runs": items, "total_count": len(items)}
            self.assertTrue(url.path.endswith("/pulls/3/comments"))
            self.assertIs(response_type, list)
            return comments
        # request：模拟分页后的 Gitee CI 和评论接口，校验真实请求形状。

        return Mock(side_effect=request)
    # _platform_api：只替换平台 HTTP 结果，保留门禁和参数处理。

    def _execute_inputs(self, target: str, source: str, *, review_status: str = "passed"):
        pr = self._platform_payload(target, source)
        evidence = self._root / "review.json"
        evidence.write_text(json.dumps({
            "report_kind": "pipeline", "review_id": "review-source", "status": "completed", "head_sha": source,
            "gitee_pr": {"number": 3, "repository": "example/preflight", "head_sha": source, "target_sha": target,
                         "target_ref": "target", "head_ref": "source", "merge_base_sha": self._base},
            "review_gate": {"head_sha": source, "status": review_status, "blockers": []},
        }), encoding="utf-8")
        ci = {"id": 7, "name": "cpp", "head_sha": source, "status": "completed", "conclusion": "success"}
        approval = {"id": 4, "user": {"login": "Alice"}, "body": f"/approve-merge {source} {target}"}
        api = self._platform_api({"cpp": [ci]}, [approval])
        flags = ("--risk-policy", self._policy(), "--require-ci", "cpp", "--execute-merge", str(evidence))
        return pr, api, flags
    # _execute_inputs：准备绑定源目标版本的主图报告、CI 与版本审批。

    def test_execute_merge_checks_platform_side_effect_and_actual_git_tree(self) -> None:
        target = self._commit("target", self._base, "target.txt", "target-new")
        source = self._commit("source", self._base, "source.txt", "source-new")
        pr, evidence_api, flags = self._execute_inputs(target, source)
        self._git("checkout", "target")
        self._git("merge", "--no-ff", "--no-edit", source)
        merged = self._git("rev-parse", "HEAD")

        def api(path, **options):
            if path.endswith("/merge"):
                return _request_pr_api(path, **options)
            return evidence_api(path, **options)
        # api：用本地证据替换 CI 和评论请求，保留执行合并的 HTTP 请求构造。

        def git(repo, *args):
            if args[0] == "fetch":
                return run_git(repo, *[str(self._repo) if arg == "origin" else arg for arg in args])
            return run_git(repo, *args)
        # git：从本地模拟的远端分支获取真实合并提交，其他命令原样执行。

        with patch.dict("os.environ", {"GITEE_TOKEN": "offline-token"}), \
                patch("code_review.gitee_pr._request_pr_api", side_effect=api), \
                patch("code_review.gitee_pr.urlopen") as send, \
                patch("code_review.gitee_merge._read_pr", return_value=self._payload(merged, source, "merged")), \
                patch("code_review.gitee_merge.run_git", side_effect=git):
            endpoint = "https://gitee.com/api/v5/repos/example/preflight/pulls/3/merge"
            response = send.return_value.__enter__.return_value
            response.geturl.return_value = endpoint
            response.read.return_value = b""
            code, result, _ = self._invoke(pr, self._checks("print('build')"), flags=flags)
        request = send.call_args.args[0]
        self.assertEqual((request.get_method(), request.full_url), ("PUT", endpoint))
        self.assertEqual(request.get_header("Authorization"), "token offline-token")
        self.assertEqual(json.loads(request.data), {"merge_method": "merge", "prune_source_branch": False,
                                                    "close_related_issue": False})
        self.assertEqual((code, result["status"]), (0, "merged"))
        self.assertEqual(result["verification"]["parents"], [target, source])
        self.assertEqual(result["verification"]["commit_sha"], merged)
        self.assertNotIn("offline-token", json.dumps(result))
        preflight = json.loads(Path(result["preflight_report"]).read_text(encoding="utf-8"))
        self.assertEqual(result["verification"]["tree_sha"], preflight["merge_preview"]["tree_sha"])
    # test_execute_merge_checks_platform_side_effect_and_actual_git_tree：核对真实入口的请求、门禁与 Git 结果。

    def test_execute_merge_never_writes_when_target_changes(self) -> None:
        target = self._commit("target", self._base, "target.txt", "target-new")
        source = self._commit("source", self._base, "source.txt", "source-new")
        newer = self._commit("target", target, "target.txt", "target-newer")
        pr, evidence_api, flags = self._execute_inputs(target, source)
        with patch.dict("os.environ", {"GITEE_TOKEN": "offline-token"}), \
                patch("code_review.gitee_pr._request_pr_api", evidence_api), \
                patch("code_review.gitee_merge.request_pr_merge") as send:
            code, result, _ = self._invoke(pr, self._checks("print('build')"),
                                           latest=self._platform_payload(newer, source), flags=flags)
        send.assert_not_called()
        self.assertEqual((code, result["status"]), (3, "blocked"))
        self.assertIn({"source": "pull_request_version", "reason": "changed"}, result["merge_gate"]["blockers"])
    # test_execute_merge_never_writes_when_target_changes：版本检查发现目标移动时不发合并请求。

    def test_uncertain_merge_response_checks_platform_once(self) -> None:
        target = self._commit("target", self._base, "target.txt", "target-new")
        source = self._commit("source", self._base, "source.txt", "source-new")
        pr, evidence_api, flags = self._execute_inputs(target, source)
        with patch.dict("os.environ", {"GITEE_TOKEN": "offline-token"}), \
                patch("code_review.gitee_pr._request_pr_api", evidence_api), \
                patch("code_review.gitee_merge.request_pr_merge", side_effect=InputError("响应超时")) as send, \
                patch("code_review.gitee_merge._read_pr", return_value=pr) as readback:
            code, result, _ = self._invoke(pr, self._checks("print('build')"), flags=flags)
        send.assert_called_once()
        readback.assert_called_once()
        self.assertEqual((code, result["status"]), (3, "merge_unconfirmed"))
        self.assertEqual(result["request"], {"status": "error", "error": "响应超时"})
    # test_uncertain_merge_response_checks_platform_once：请求异常时读回状态且不重复写入。

    def test_execute_merge_rejects_blocked_review_before_preflight(self) -> None:
        target = self._commit("target", self._base, "target.txt", "target-new")
        source = self._commit("source", self._base, "source.txt", "source-new")
        pr, _, flags = self._execute_inputs(target, source, review_status="blocked")
        argv = ["code_review", "--repo", str(self._repo), "--gitee-pr", "3", "--merge-preflight",
                "--checks-config", self._checks("print('build')"), *flags]
        error = io.StringIO()
        with patch.dict("os.environ", {"GITEE_TOKEN": "offline-token"}), patch("sys.argv", argv), \
                patch("code_review.gitee_pr._read_pr", return_value=pr), \
                patch("code_review.merge_preflight.run_merge_preflight") as preflight, \
                patch("code_review.gitee_merge.request_pr_merge") as send, redirect_stderr(error):
            self.assertEqual(main(), 2)
        preflight.assert_not_called()
        send.assert_not_called()
        self.assertIn("无阻塞的评审报告", error.getvalue())
    # test_execute_merge_rejects_blocked_review_before_preflight：主图发现尚未解决时，禁止进入合并步骤。

    def test_platform_gate_passes_with_current_ci_and_versioned_approval(self) -> None:
        target = self._commit("target", self._base, "target.txt", "high-risk-target-only")
        source = self._commit("source", self._base, "source.txt", "sensitive-source")
        ci = {"id": 7, "name": "cpp", "head_sha": source, "status": "completed", "conclusion": "success"}
        approval = {"id": 4, "user": {"login": "Alice"}, "body": f"/approve-merge {source} {target}"}
        platform = self._platform_api({"cpp": [ci]}, [approval])
        flags = ("--risk-policy", self._policy(), "--require-ci", "cpp")
        with patch("code_review.gitee_pr._request_pr_api", platform):
            code, result, _ = self._invoke(self._platform_payload(target, source), self._checks("print('build')"), flags=flags)
        self.assertEqual((code, result["status"]), (0, "passed"))
        self.assertEqual(result["gitee_platform"]["accepted_testers"], ["Bob"])
        self.assertEqual(result["gitee_ci"]["checks"], [{**ci}])
        self.assertEqual(result["risk_approval"]["risk"]["author"], "maintainer")
        self.assertEqual(result["risk_approval"]["risk"]["tier"], "medium")
        self.assertEqual(result["risk_approval"]["approvals"], [{"reviewer": "alice", "comment_id": 4}])
        self.assertIn(f"/commits/{source}/check-runs?", platform.call_args_list[0].args[0])
    # test_platform_gate_passes_with_current_ci_and_versioned_approval：通过真实入口核对身份、版本和风险范围。

    def test_missing_pending_and_stale_evidence_cannot_pass_merge_gate(self) -> None:
        target = self._commit("target", self._base, "target.txt", "target-new")
        source = self._commit("source", self._base, "source.txt", "source-new")
        success = {"id": 1, "head_sha": source, "status": "completed", "conclusion": "success"}
        runs = {
            "pending": [{**success, "name": "pending"}, {**success, "name": "pending", "id": 2, "status": "queued"}],
            "stale": [{**success, "name": "stale", "head_sha": self._base}],
            "failed": [{**success, "name": "failed", "conclusion": "failure"}],
        }
        pair = f"{source} {target}"
        comments = [
            {"id": 2, "user": {"login": "alice"}, "body": f"/approve-merge {pair}"},
            {"id": 3, "user": {"login": "ALICE"}, "body": f"/approve-merge {pair}"},
            {"id": 4, "user": {"login": "bob"}, "body": f"/approve-merge {source} {self._base}"},
            {"id": 5, "user": {"login": "stranger"}, "body": f"/approve-merge {pair}"},
            {"id": 6, "user": {"login": "bob"}, "body": f"/approve-merge {pair}"},
            {"id": 7, "user": {"login": "bob"}, "body": f"/revoke-merge {pair}"},
        ]
        flags = ("--risk-policy", self._policy(high_risk=True), *(
            argument for name in ("pending", "stale", "failed", "missing") for argument in ("--require-ci", name)
        ))
        with patch("code_review.gitee_pr._request_pr_api", self._platform_api(runs, comments)):
            code, result, _ = self._invoke(self._platform_payload(target, source, ready=False),
                                           self._checks("print('build')"), flags=flags)
        self.assertEqual((code, result["status"]), (3, "blocked"))
        self.assertEqual(result["checks"], {"build": "passed", "tests": "passed"})
        self.assertEqual([item["reason"] for item in result["gitee_ci"]["blockers"]],
                         ["not_completed", "head_mismatch", "not_successful", "missing"])
        self.assertEqual(result["risk_approval"]["approvals"], [{"reviewer": "alice", "comment_id": 3}])
        self.assertEqual(result["risk_approval"]["remaining_approvals"], 1)
        self.assertIn({"source": "gitee_platform", "reason": "not_ready"}, result["merge_gate"]["blockers"])
    # test_missing_pending_and_stale_evidence_cannot_pass_merge_gate：防止旧检查、未完成检查、撤销票和重复票放行。
