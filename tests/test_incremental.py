"""用真实提交与离线模型响应验收增量复审。"""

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
    from code_review.evidence_check import PLAN_PROMPT
    from code_review.incremental import PROMPT


@unittest.skipIf(build_review_graph is None, "需要项目虚拟环境中的图和模型依赖")
class IncrementalReviewTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self._root = Path(temporary.name)
        self._repo = self._root / "contract"
        create_contract_demo(self._repo)
    # setUp：创建带有未修复和有保护版本的真实 Git 历史。

    def _invoke(self, complete, *args: str) -> tuple[int, dict]:
        output = io.StringIO()
        client = Mock(model_name="offline", complete=Mock(side_effect=complete))
        argv = ["code_review", "--review-pipeline", "--intent", CHANGE_INTENT,
                "--reports-dir", str(self._root / "reports"), *args]
        with patch("sys.argv", argv), redirect_stdout(output), redirect_stderr(io.StringIO()), \
                patch.dict("os.environ", {"DEEPSEEK_API_KEY": "offline"}), \
                patch("code_review.model.DeepSeekReviewer", return_value=client):
            code = main()
        return code, json.loads(output.getvalue()) if output.getvalue() else {}
    # _invoke：通过真实 CLI 运行图，以人工响应代替模型调用。

    def _original_report(self, *flags: str) -> Path:
        def complete(messages, tools=None):
            if "本工作者的审查侧重点" in messages[0]["content"]:
                return response(findings=[CANDIDATE])
            return vote_response("confirmed", [LABEL_EVIDENCE])
        # complete：在初次评审中产生并确认一条开放候选。

        code, original = self._invoke(complete, "--repo", str(self._repo), "--base", "plain-base", "--head", "plain-head", *flags)
        self.assertEqual(code, 3)
        return Path(original["report_paths"]["json"])
    # _original_report：生成正常主图报告作为增量复审的输入。

    def _commit_marker(self, filename: str) -> str:
        (self._repo / filename).write_text("// Unrelated change.\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self._repo), "add", filename], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self._repo), "-c", "user.name=Review Test",
                        "-c", "user.email=review@example.invalid", "-c", "commit.gpgsign=false",
                        "commit", "-m", "Add a marker"], check=True, capture_output=True)
        return subprocess.check_output(["git", "-C", str(self._repo), "rev-parse", "HEAD"], text=True).strip()
    # _commit_marker：增加与原问题无关的源码改动并返回新提交。

    def test_fixed_issue_has_new_head_evidence_and_diff_only_discovery(self) -> None:
        original = self._original_report()

        def complete(messages, tools=None):
            material = json.loads(messages[1]["content"])
            self.assertEqual(material["changed_files"], [{"status": "M", "path": "caller.cpp"}])
            if messages[0]["content"].startswith(PROMPT):
                self.assertEqual({item["path"] for item in material["files"]}, {"caller.cpp", "label.cpp"})
                self.assertEqual(material["candidate"]["evidence"], CANDIDATE["evidence"])
                return vote_response("rejected", [
                    {"version": "head", "path": "caller.cpp", "start_line": 8, "end_line": 9,
                     "quote": "    if (label == nullptr) {\n        return 0;"},
                ], reason="调用方新增判空并提前返回")
            if tools:
                self.assertEqual([item["path"] for item in material["files"]], ["caller.cpp"])
                return response()
            if messages[0]["content"].startswith(PLAN_PROMPT):
                return {**response(), "raw_response": json.dumps({
                    "queries": ["load_label", "label_length", "load_label(bool"], "reason": "核对实现和调用方",
                })}
            searches = material["search_results"]
            self.assertEqual([call["args"]["query"] for call in searches],
                             ["load_label", "label_length", "load_label(bool"])
            self.assertTrue(all(call["result"]["commit_sha"] == material["head_sha"] for call in searches))
            return response()
        # complete：重放带签名片段的补查计划，复核用真实 head 中的保护逻辑关闭旧问题。

        code, result = self._invoke(complete, "--re-review", str(original), "--head", "guarded-head")
        self.assertEqual(code, 0)
        incremental = result["incremental_review"]
        self.assertEqual(incremental["issues"][0]["outcome"], "resolved")
        self.assertEqual(incremental["issues"][0]["evidence"][0]["commit_sha"], incremental["head_sha"])
        self.assertEqual(result["review_gate"]["status"], "passed")
        self.assertEqual(result["discovery"]["status"], "completed")
        self.assertEqual(result["discovery"]["model_attempts"], 4)
        self.assertEqual(result["discovery"]["tool_attempts"], 3)
        saved = json.loads(Path(result["report_paths"]["json"]).read_text(encoding="utf-8"))
        self.assertEqual(saved["incremental_review"]["issues"][0]["evidence_head_sha"], incremental["base_sha"])
    # test_fixed_issue_has_new_head_evidence_and_diff_only_discovery：核对旧位置、新证据与增量范围。

    def test_base_only_evidence_keeps_issue_and_followup_reuses_id(self) -> None:
        original = self._original_report()
        subprocess.run(["git", "-C", str(self._repo), "checkout", "--detach", "plain-head"],
                       check=True, capture_output=True)

        def complete(messages, tools=None):
            if messages[0]["content"].startswith(PROMPT):
                return next(verdicts)
            if tools:
                return response()
            return {**response(), "raw_response": '{"queries":[],"reason":"离线测试"}'}
        # complete：第一轮只引用旧版本，第二轮提供新版本的未修复证据。

        verdicts = iter([vote_response("rejected", [{**LABEL_EVIDENCE, "version": "base"}]),
                         vote_response("confirmed", [LABEL_EVIDENCE])])
        code, first = self._invoke(complete, "--re-review", str(original), "--head", self._commit_marker("first.cpp"))
        self.assertEqual(code, 3)
        issue = first["incremental_review"]["issues"][0]
        self.assertEqual(issue["outcome"], "unresolved")
        code, second = self._invoke(complete, "--re-review", first["report_paths"]["json"],
                                    "--head", self._commit_marker("second.cpp"))
        self.assertEqual(code, 3)
        self.assertEqual(second["incremental_review"]["round"], 2)
        self.assertEqual(second["review_gate"]["blockers"], [
            {"source": "incremental_review", "reason": "still_present", "issue_id": issue["issue_id"]},
        ])
    # test_base_only_evidence_keeps_issue_and_followup_reuses_id：零新增候选时也要保留未修复问题。

    def test_same_and_non_descendant_head_fail_before_model(self) -> None:
        original = self._original_report()
        unexpected = Mock(side_effect=AssertionError("版本错误不应调用模型"))
        for head in ("plain-head", "plain-base"):
            with self.subTest(head=head):
                self.assertEqual(self._invoke(unexpected, "--re-review", str(original), "--head", head)[0], 2)
        unexpected.assert_not_called()
    # test_same_and_non_descendant_head_fail_before_model：拒绝同一版本或倒退版本。

    def test_new_approval_uses_whole_change_and_cannot_be_omitted(self) -> None:
        policy = self._root / "risk.json"
        policy.write_text(json.dumps({
            "low_risk_paths": ["caller.cpp"], "sensitive_paths": [], "high_risk_paths": ["label.cpp"],
            "trusted_authors": ["maintainer"], "reviewers": ["alice", "bob"],
        }), encoding="utf-8")
        flags = ("--risk-policy", str(policy), "--author", "maintainer")
        original = self._original_report(*flags)
        unexpected = Mock(side_effect=AssertionError("遗漏审批策略不应调用模型"))
        self.assertEqual(self._invoke(unexpected, "--re-review", str(original), "--head", "guarded-head")[0], 2)
        unexpected.assert_not_called()

        def complete(messages, tools=None):
            if messages[0]["content"].startswith(PROMPT):
                return vote_response("rejected", [
                    {"version": "head", "path": "caller.cpp", "start_line": 8, "end_line": 9,
                     "quote": "    if (label == nullptr) {\n        return 0;"},
                ], reason="保护逻辑阻止旧问题")
            if tools:
                return response()
            return {**response(), "raw_response": '{"queries":[],"reason":"离线测试"}'}
        # complete：模拟旧问题已修复，留下新提交的独立审批要求。

        code, result = self._invoke(complete, "--re-review", str(original), "--head", "guarded-head", *flags)
        self.assertEqual(code, 3)
        self.assertEqual(result["incremental_review"]["issues"][0]["outcome"], "resolved")
        self.assertEqual(result["approval"]["risk"]["tier"], "high")
        self.assertEqual(result["approval"]["risk"]["matched_paths"]["high_risk_paths"], ["label.cpp"])
        self.assertEqual(result["approval"]["remaining_approvals"], 2)
    # test_new_approval_uses_whole_change_and_cannot_be_omitted：小范围修复不降低整个变更的风险等级。
