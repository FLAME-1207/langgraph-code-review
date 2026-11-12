"""用 Gitee 形状的响应和真实 Git 历史验证 PR 评审入口。"""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from code_review.__main__ import main
from contract_fixture import CHANGE_INTENT, create_contract_demo
from test_parallel_review import CANDIDATE, build_review_graph, response
from test_repair import EDIT, NEW_LINES, OLD_LINE, start_human_review
from test_review_pipeline import CALLER_LOOKUP, LABEL_EVIDENCE, vote_response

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
        self._git(self._fixture, "push", str(self._remote), "main:refs/heads/main", "plain-head:refs/pull/7/head",
                  "plain-head:refs/heads/change")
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
            "head": {"sha": self._git(self._fixture, "rev-parse", version), "ref": "change",
                     "repo": {"full_name": "example/contract"}}, "state": "open",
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

    def _initial_review(self, *args: str) -> dict:
        def complete(messages, tools=None):
            system, material = messages[0]["content"], json.loads(messages[1]["content"])
            if "本工作者的审查侧重点" in system:
                self.assertEqual(material["intent"], CHANGE_INTENT)
                self.assertEqual(material["changed_files"], [{"path": "label.cpp", "status": "M"}])
                return response(findings=[CANDIDATE])
            if len(messages) == 2:
                return response(calls=[CALLER_LOOKUP])
            return vote_response("confirmed", [LABEL_EVIDENCE, {
                "version": "head", "path": "caller.cpp", "start_line": 7, "end_line": 7, "quote": OLD_LINE,
            }])
        # complete：确认目标分支的独立提交没有进入 PR 差异，再生成已确认的旧问题。

        code, summary, _ = self._invoke(complete, args=args)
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

    def _authorize_repair(self) -> dict:
        from code_review.human_review import resume_human_review

        original = self._initial_review("--human-review", "--non-interactive", "--checks-profile", "contract")
        report = Path(original["report_paths"]["json"])
        decision = self._root / "decision.json"
        decision.write_text(json.dumps({
            "review_id": original["review_id"], "head_sha": original["gitee_pr"]["head_sha"], "reviewer": "reviewer",
            "decisions": [{"finding_id": "F0001", "action": "request_fix", "reason": "离线验证"}],
        }), encoding="utf-8")
        resume_human_review(str(report.parent), str(decision))
        return original
    # _authorize_repair：生成绑定 Gitee PR 的报告并记录一条人工修复决定。

    def _push_repair(self, original: dict, complete, *, head_sha: str | None = None) -> tuple[int, dict]:
        pr = original["gitee_pr"]
        payload = {"number": pr["number"], "state": "open", "body": CHANGE_INTENT,
                   "base": {"ref": "main", "sha": self._target, "repo": {"full_name": "example/contract"}},
                   "head": {"ref": "change", "sha": head_sha or pr["head_sha"],
                            "repo": {"full_name": "example/contract"}}}
        argv = ["code_review", "--repair-report", original["report_paths"]["json"], "--finding-id", "F0001",
                "--push-repair", "--checks-profile", "contract", "--reports-dir", str(self._root / "reports")]
        output = io.StringIO()
        client = Mock(model_name="offline", complete=complete)
        with patch("sys.argv", argv), patch("code_review.gitee_pr._read_pr", return_value=payload), \
                patch("code_review.__main__._make_model_client", return_value=client), \
                redirect_stdout(output), redirect_stderr(io.StringIO()):
            code = main()
        return code, json.loads(output.getvalue())
    # _push_repair：运行自动修复 CLI，只替换 Gitee API 和模型，推送到真实 Git 裸库。

    def _repair_model(self, *, new_text: str = NEW_LINES, before_recheck=None, multiple_files: bool = False):
        def complete(messages, tools=None):
            system = messages[0]["content"]
            if "你负责修复" in system:
                files = json.loads(messages[1]["content"])["files"]
                self.assertIn("caller.cpp", files)
                edits = [{"target": "caller.cpp", "old_text": OLD_LINE, "new_text": new_text}]
                if multiple_files:
                    self.assertIn("label.cpp", files)
                    edits.append({"target": "label.cpp", "old_text": "    return nullptr;",
                                  "new_text": "    return nullptr; // 缺省值由调用方处理。"})
                return {**response(), "raw_response": json.dumps({"edits": edits, "reason": EDIT["reason"]})}
            if system.startswith(PROMPT):
                if before_recheck is not None:
                    before_recheck()
                if new_text == NEW_LINES:
                    return vote_response("rejected", [
                        {"version": "head", "path": "caller.cpp", "start_line": 8, "end_line": 9,
                         "quote": "    if (label == nullptr) {\n        return 0;"},
                    ], reason="调用方已判空")
                return vote_response("confirmed", [
                    {"version": "head", "path": "caller.cpp", "start_line": 7, "end_line": 7, "quote": new_text},
                ], reason="调用方仍未判空")
            if tools:
                return response()
            return {**response(), "raw_response": '{"queries":[],"reason":"现有材料足够"}'}
        # complete：模拟 AI 生成指定修复，并用固定新源码复查旧问题。

        return Mock(side_effect=complete)
    # _repair_model：构造可选正确修复、错误修复及并发推送的离线模型。

    @unittest.skipUnless(start_human_review is not None and shutil.which("g++"), "需要人工检查点与 g++")
    def test_pr_repair_pushes_the_tested_ai_commit_and_rejects_stale_retry(self) -> None:
        original = self._authorize_repair()
        dirty = b"// Original worktree is dirty.\n"
        (self._repo / "caller.cpp").write_bytes(dirty)
        code, result = self._push_repair(original, self._repair_model(multiple_files=True))
        self.assertEqual(code, 0, result)
        self.assertEqual(result["status"], "pushed")
        new_head = result["repair_head_sha"]
        self.assertEqual(self._git(self._remote, "rev-parse", "refs/heads/change"), new_head)
        self.assertEqual(self._git(self._remote, "rev-parse", "refs/heads/main"), self._target)
        self.assertEqual(self._git(self._repo, "rev-parse", f"{new_head}^"), original["gitee_pr"]["head_sha"])
        self.assertEqual(self._git(self._repo, "rev-parse", result["local_ref"]), new_head)
        self.assertIn(NEW_LINES, self._git(self._repo, "show", f"{new_head}:caller.cpp").replace("\r\n", "\n"))
        self.assertIn("return nullptr; // 缺省值由调用方处理。", self._git(self._repo, "show", f"{new_head}:label.cpp"))
        self.assertEqual(result["repair"]["targets"], ["caller.cpp", "label.cpp"])
        self.assertEqual((self._repo / "caller.cpp").read_bytes(), dirty)
        self.assertTrue(Path(result["repair"]["report_paths"]["patch"]).is_file())
        review = result["review"]
        self.assertEqual(review["review_gate"]["head_sha"], new_head)
        self.assertEqual(review["checks"]["tests"], "passed")
        self.assertEqual([item["outcome"] for item in review["issues"]], ["resolved"])
        unexpected = Mock(side_effect=AssertionError("过期报告不应再次调用模型"))
        code, stale = self._push_repair(original, unexpected, head_sha=new_head)
        self.assertEqual(code, 3, stale)
        self.assertIn("已变化", stale["error"])
        unexpected.assert_not_called()
    # test_pr_repair_pushes_the_tested_ai_commit_and_rejects_stale_retry：验证多文件补丁进入同一提交并通过复审与推送。

    @unittest.skipUnless(start_human_review is not None and shutil.which("g++"), "需要人工检查点与 g++")
    def test_pr_repair_keeps_blocked_commit_local(self) -> None:
        original = self._authorize_repair()
        code, result = self._push_repair(original, self._repair_model(new_text=OLD_LINE.replace(";", " + 0;")))
        self.assertEqual(code, 3, result)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["review"]["checks"]["tests"], "failed")
        self.assertEqual(self._git(self._repo, "rev-parse", result["local_ref"]), result["repair_head_sha"])
        self.assertEqual(self._git(self._remote, "rev-parse", "refs/heads/change"), original["gitee_pr"]["head_sha"])
    # test_pr_repair_keeps_blocked_commit_local：验证失败的测试和旧问题阻止推送并保留审计材料。

    @unittest.skipUnless(start_human_review is not None and shutil.which("g++"), "需要人工检查点与 g++")
    def test_pr_repair_blocks_a_fix_that_changes_the_return_contract(self) -> None:
        original = self._authorize_repair()
        empty_return = '    return "";'

        def complete(messages, tools=None):
            system = messages[0]["content"]
            if "你负责修复" in system:
                return {**response(), "raw_response": json.dumps({"reason": "通过空字符串避免空指针", "edits": [
                    {"target": "label.cpp", "old_text": "    return nullptr;", "new_text": empty_return},
                ]})}
            if system.startswith(PROMPT):
                return vote_response("rejected", [{
                    "version": "head", "path": "label.cpp", "start_line": 6, "end_line": 6, "quote": empty_return,
                }], reason="strlen 不再收到空指针")
            if tools:
                return response()
            return {**response(), "raw_response": '{"queries":[],"reason":"现有材料足够"}'}
        # complete：复现模型因原症状消失而错误放行改变接口约定的补丁。

        code, result = self._push_repair(original, Mock(side_effect=complete))
        self.assertEqual(code, 3, result)
        self.assertEqual(result["status"], "blocked")
        review = result["review"]
        self.assertEqual([item["outcome"] for item in review["issues"]], ["resolved"])
        report = json.loads(Path(review["report_paths"]["json"]).read_text(encoding="utf-8"))
        self.assertIn("load_label(false) must return nullptr", report["check_results"]["tests"]["output"])
        self.assertEqual(self._git(self._remote, "rev-parse", "refs/heads/change"), original["gitee_pr"]["head_sha"])
    # test_pr_repair_blocks_a_fix_that_changes_the_return_contract：模型关闭旧候选时仍用契约测试阻止错误推送。

    @unittest.skipUnless(start_human_review is not None and shutil.which("g++"), "需要人工检查点与 g++")
    def test_pr_repair_lease_protects_a_concurrently_updated_branch(self) -> None:
        original = self._authorize_repair()

        def advance_source():
            self._git(self._fixture, "push", str(self._remote), "guarded-head:refs/heads/change")
        # advance_source：更新真实远端分支，让 Gitee API 测试替身仍返回旧版本。

        code, result = self._push_repair(original, self._repair_model(before_recheck=advance_source))
        self.assertEqual(code, 3, result)
        self.assertEqual(result["status"], "push_unconfirmed")
        self.assertEqual(result["review"]["review_gate"]["status"], "passed")
        self.assertEqual(self._git(self._remote, "rev-parse", "refs/heads/change"),
                         self._git(self._fixture, "rev-parse", "guarded-head"))
    # test_pr_repair_lease_protects_a_concurrently_updated_branch：验证 API 未看到并发更新时 Git 仍保护源分支。

    def _auto_model(self, original_head: str, candidates: list[dict], *, unavailable: bool = False):
        def complete(messages, tools=None):
            system = messages[0]["content"]
            material = json.loads(messages[1]["content"])
            if "你负责修复" in system:
                if unavailable:
                    return {**response(), "raw_response": '{"edits":[],"reason":"证据不足"}'}
                if material["candidate"]["title"] == CANDIDATE["title"]:
                    edit = {"target": "caller.cpp", "old_text": OLD_LINE, "new_text": NEW_LINES}
                else:
                    edit = {"target": "label.cpp", "old_text": '        return "bad";', "new_text": '        return "custom";'}
                self.assertIn(edit["old_text"], material["files"][edit["target"]])
                return {**response(), "raw_response": json.dumps({"edits": [edit], "reason": "修复已确认候选"})}
            if "本工作者的审查侧重点" in system:
                return response(findings=candidates if material["head_sha"] == original_head else [])
            if "candidate" not in material:
                return {**response(), "raw_response": '{"queries":[],"reason":"现有材料足够"}'}
            if len(messages) == 2:
                return response(calls=[CALLER_LOOKUP])
            head = material["head_sha"]
            if material["candidate"]["title"] == CANDIDATE["title"]:
                source = self._git(self._repo, "show", f"{head}:caller.cpp").splitlines()
                fixed = OLD_LINE not in source
                end_line = 11 if fixed else 7
                evidence = {"version": "head", "path": "caller.cpp", "start_line": 7, "end_line": end_line,
                            "quote": "\n".join(source[6:end_line])}
            else:
                source = self._git(self._repo, "show", f"{head}:label.cpp").splitlines()
                fixed = source[3] == '        return "custom";'
                evidence = {"version": "head", "path": "label.cpp", "start_line": 4, "end_line": 4, "quote": source[3]}
            return vote_response("rejected" if fixed else "confirmed", [evidence])
        # complete：离线模型逐项生成补丁，并根据真实提交中的代码投票。

        return Mock(side_effect=complete)
    # _auto_model：模拟不同候选的独立补丁或模型无法提出修复。

    @unittest.skipUnless(start_human_review is not None and shutil.which("g++"), "需要人工检查点与 g++")
    def test_auto_repair_keeps_local_progress_and_pushes_after_all_confirmed_issues(self) -> None:
        self._git(self._fixture, "checkout", "-b", "two-issues", "plain-head")
        label = self._fixture / "label.cpp"
        label.write_bytes(label.read_bytes().replace(b'"custom"', b'"bad"'))
        self._git(self._fixture, "commit", "-am", "Break custom label length")
        self._git(self._fixture, "push", str(self._remote), "two-issues:refs/pull/7/head", "two-issues:refs/heads/change")
        start = self._git(self._fixture, "rev-parse", "two-issues")
        second = {**CANDIDATE, "title": "自定义标签长度错误", "start_line": 4, "end_line": 4,
                  "evidence": '        return "bad";', "trigger": "custom=true", "impact": "自定义标签长度为 3",
                  "suggested_fix": "恢复约定的自定义标签"}
        model = self._auto_model(start, [CANDIDATE, second])
        with patch("sys.stdin", io.StringIO("c\nc\n")) as terminal, patch.object(terminal, "isatty", return_value=True):
            code, summary, stderr = self._invoke(model, version="two-issues", args=("--auto-repair", "--checks-profile", "contract"))
        self.assertEqual(code, 0, summary)
        self.assertNotIn("评审人 [", stderr)
        repair = summary["repair"]
        self.assertEqual(repair["status"], "pushed")
        first, final = repair["attempts"]
        self.assertEqual(first["status"], "progress")
        self.assertEqual(first["review"]["checks"]["tests"], "failed")
        self.assertEqual(final["base_sha"], first["repair_head_sha"])
        self.assertEqual(final["status"], "passed")
        head = repair["repair_head_sha"]
        self.assertEqual(self._git(self._remote, "rev-parse", "refs/heads/change"), head)
        self.assertEqual(self._git(self._remote, "rev-parse", f"{head}^^"), start)
        self.assertEqual(repair["remaining_issues"], [])
        self.assertEqual([item["outcome"] for item in repair["review"]["issues"]], ["resolved", "resolved"])
    # test_auto_repair_keeps_local_progress_and_pushes_after_all_confirmed_issues：只确认一次并累计两个独立修复。

    @unittest.skipUnless(start_human_review is not None and shutil.which("g++"), "需要人工检查点与 g++")
    def test_auto_repair_stops_when_confirmed_issue_cannot_be_fixed(self) -> None:
        start = self._git(self._fixture, "rev-parse", "plain-head")
        model = self._auto_model(start, [CANDIDATE], unavailable=True)
        with patch("sys.stdin", io.StringIO("c\n")) as terminal, patch.object(terminal, "isatty", return_value=True):
            code, summary, _ = self._invoke(model, args=("--auto-repair", "--checks-profile", "contract"))
        self.assertEqual(code, 3, summary)
        repair = summary["repair"]
        self.assertEqual(repair["status"], "unresolved")
        self.assertEqual(repair["remaining_issues"], [f"{summary['review_id']}/F0001"])
        self.assertEqual([item["status"] for item in repair["attempts"]], ["patch_failed", "patch_failed"])
        attempts = [json.loads(call.args[0][1]["content"]) for call in model.call_args_list
                    if "你负责修复" in call.args[0][0]["content"]]
        self.assertIn("证据不足", attempts[1]["previous_attempt"]["error"])
        self.assertEqual(self._git(self._remote, "rev-parse", "refs/heads/change"), start)
    # test_auto_repair_stops_when_confirmed_issue_cannot_be_fixed：有限重试后保留失败原因和未解决候选。
