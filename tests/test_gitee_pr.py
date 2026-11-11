"""用 Gitee 形状的响应和真实 Git 历史验证 PR 评审入口。"""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from code_review.__main__ import main
from contract_fixture import CHANGE_INTENT, create_contract_demo
from test_parallel_review import CANDIDATE, build_review_graph, response
from test_review_pipeline import LABEL_EVIDENCE, vote_response

if build_review_graph is not None:
    from code_review.incremental import PROMPT


@unittest.skipIf(build_review_graph is None, "需要项目虚拟环境中的图和模型依赖")
class GiteePullRequestTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self._root = Path(temporary.name).resolve()
        self._fixture = self._root / "fixture"
        self._remote = self._root / "remote.git"
        self._repo = self._root / "checkout"
        create_contract_demo(self._fixture)
        self._git(self._root, "init", "--bare", str(self._remote))
        self._git(self._fixture, "checkout", "-b", "main", "plain-base")
        (self._fixture / "target_only.cpp").write_text("// 目标分支的独立修改。\n", encoding="utf-8")
        self._git(self._fixture, "add", "target_only.cpp")
        self._git(self._fixture, "commit", "-m", "Advance the target independently")
        self._git(self._fixture, "push", str(self._remote), "main:refs/heads/main", "plain-head:refs/pull/7/head")
        self._git(self._root, "clone", "--no-local", "--single-branch", "--no-tags", "--branch", "main",
                  str(self._remote), str(self._repo))
        origin = "https://gitee.com/example/contract.git"
        self._git(self._repo, "remote", "set-url", "origin", origin)
        self._git(self._repo, "config", f"url.{self._remote.as_uri()}.insteadOf", origin)
        self._target = self._git(self._fixture, "rev-parse", "main")
        with self.assertRaises(subprocess.CalledProcessError):
            self._git(self._repo, "cat-file", "-t", self._git(self._fixture, "rev-parse", "plain-head"))
    # setUp：创建真实目标分支和 PR 引用，让初次评审必须获取本地缺失的提交。

    def _git(self, repo: Path, *args: str) -> str:
        result = subprocess.run([
            "git", "-C", str(repo), "-c", "user.name=PR Test", "-c", "user.email=pr@example.invalid",
            "-c", "commit.gpgsign=false", *args,
        ], check=True, capture_output=True)
        return result.stdout.decode("utf-8").strip()
    # _git：在临时仓库执行真实 Git 操作，构造并核对固定版本证据。

    def _invoke(self, complete, *, version: str = "plain-head", number: int = 7,
                target_ref: str = "main", args: tuple[str, ...] = ()) -> tuple[int, dict, str]:
        payload = {
            "number": number, "title": "修改标签返回约定", "body": CHANGE_INTENT,
            "base": {"ref": target_ref, "sha": self._target, "repo": {"full_name": "example/contract"}},
            "head": {"sha": self._git(self._fixture, "rev-parse", version)},
        }
        endpoint = f"https://gitee.com/api/v5/repos/example/contract/pulls/{number}"
        reply = Mock()
        reply.geturl.return_value = endpoint
        reply.read.return_value = json.dumps(payload).encode("utf-8")
        connection = Mock()
        connection.__enter__ = Mock(return_value=reply)
        connection.__exit__ = Mock(return_value=False)
        client = Mock(model_name="offline", complete=Mock(side_effect=complete))
        argv = ["code_review", "--repo", str(self._repo), "--review-pipeline", "--gitee-pr", str(number),
                "--reports-dir", str(self._root / "reports"), *args]
        output, errors = io.StringIO(), io.StringIO()
        with patch("sys.argv", argv), patch.dict("os.environ", {"GITEE_TOKEN": "offline-gitee-token"}), \
                patch("code_review.gitee_pr.urlopen", return_value=connection) as request, \
                patch("code_review.__main__._make_model_client", return_value=client), \
                redirect_stdout(output), redirect_stderr(errors):
            code = main()
        req = request.call_args.args[0]
        self.assertEqual(req.full_url, endpoint)
        self.assertEqual(req.get_header("Authorization"), "token offline-gitee-token")
        self.assertNotIn("offline-gitee-token", output.getvalue() + errors.getvalue())
        return code, json.loads(output.getvalue()) if output.getvalue() else {}, errors.getvalue()
    # _invoke：走真实 CLI 与图，替换 HTTP 响应和模型，保留 Git 对象获取行为。

    def _initial_review(self) -> dict:
        def complete(messages, tools=None):
            system, material = messages[0]["content"], json.loads(messages[1]["content"])
            if "本工作者的审查侧重点" in system:
                self.assertEqual(material["intent"], CHANGE_INTENT)
                self.assertEqual(material["changed_files"], [{"path": "label.cpp", "status": "M"}])
                return response(findings=[CANDIDATE])
            return vote_response("confirmed", [LABEL_EVIDENCE])
        # complete：确认目标分支的独立提交没有进入 PR 差异，再生成已确认的旧问题。

        code, summary, _ = self._invoke(complete)
        self.assertEqual(code, 3)
        self.assertEqual(summary["review_gate"]["status"], "blocked")
        saved = json.loads(Path(summary["report_paths"]["json"]).read_text(encoding="utf-8"))
        pr = summary["gitee_pr"]
        self.assertEqual(saved["gitee_pr"], pr)
        self.assertEqual(pr["target_sha"], self._target)
        self.assertEqual(pr["merge_base_sha"], self._git(self._fixture, "rev-parse", "plain-base"))
        self.assertEqual(saved["base_sha"], pr["merge_base_sha"])
        self.assertEqual(saved["head_sha"], pr["head_sha"])
        self.assertEqual(self._git(self._repo, "rev-parse", "HEAD"), self._target)
        return summary
    # _initial_review：从 PR 编号生成绑定首次版本的阻塞报告，保持本地工作区版本。

    def test_same_pr_new_commit_rechecks_old_finding(self) -> None:
        original = self._initial_review()
        self._git(self._fixture, "push", str(self._remote), "guarded-head:refs/pull/7/head")

        def complete(messages, tools=None):
            if messages[0]["content"].startswith(PROMPT):
                return vote_response("rejected", [
                    {"version": "head", "path": "caller.cpp", "start_line": 8, "end_line": 9,
                     "quote": "    if (label == nullptr) {\n        return 0;"},
                ], reason="调用方已判空")
            if tools:
                material = json.loads(messages[1]["content"])
                self.assertEqual(material["changed_files"], [{"path": "caller.cpp", "status": "M"}])
                return response()
            return {**response(), "raw_response": '{"queries":[],"reason":"现有材料足够"}'}
        # complete：验证新发现只读 PR 增量，旧候选凭新版本判空代码关闭。

        code, summary, _ = self._invoke(complete, version="guarded-head",
                                        args=("--re-review", original["report_paths"]["json"]))
        self.assertEqual(code, 0)
        self.assertEqual(summary["review_gate"]["status"], "passed")
        self.assertEqual(summary["review_gate"]["head_sha"], summary["gitee_pr"]["head_sha"])
        self.assertEqual(summary["incremental_review"]["base_sha"], original["gitee_pr"]["head_sha"])
        issue = summary["incremental_review"]["issues"][0]
        self.assertEqual(issue["outcome"], "resolved")
        self.assertEqual(issue["evidence"][0]["commit_sha"], summary["gitee_pr"]["head_sha"])
    # test_same_pr_new_commit_rechecks_old_finding：验证从真实 Git PR 引用获取新版本并关闭旧问题。

    def test_wrong_pr_changed_target_and_same_head_fail_before_model(self) -> None:
        original = self._initial_review()
        unexpected = Mock(side_effect=AssertionError("无效复审不得调用模型"))
        for number, target_ref, message in ((8, "main", "同一个 PR"),
                                            (7, "other", "目标分支或共同祖先"),
                                            (7, "main", "不同提交")):
            with self.subTest(number=number, target_ref=target_ref):
                code, _, error = self._invoke(unexpected, number=number, target_ref=target_ref,
                                              args=("--re-review", original["report_paths"]["json"]))
                self.assertEqual(code, 2)
                self.assertIn(message, error)
        unexpected.assert_not_called()
    # test_wrong_pr_changed_target_and_same_head_fail_before_model：防止把旧报告用于不兼容的 PR 或版本。
