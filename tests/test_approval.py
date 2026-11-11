"""验证风险分级、固定版本审批及两类人工操作的衔接。"""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from code_review.__main__ import main
from code_review.approval import classify_risk, load_risk_policy
from code_review.git_input import InputError
from contract_fixture import CHANGE_INTENT, create_contract_demo
from test_human_review import start_human_review
from test_parallel_review import CANDIDATE, build_review_graph, response
from test_review_pipeline import LABEL_EVIDENCE, vote_response


POLICY = {
    "low_risk_paths": ["docs/*"], "sensitive_paths": ["docs/internal/*"],
    "high_risk_paths": ["docs/internal/ci/*"], "trusted_authors": ["maintainer"],
    "reviewers": ["alice", "bob"],
}


class RiskPolicyTests(unittest.TestCase):
    def test_path_tier_and_author_minimum(self) -> None:
        cases = [
            ([], "visitor", "none", 0),
            (["docs/guide.md"], "maintainer", "low", 0),
            (["docs/guide.md"], "visitor", "low", 2),
            (["docs/guide.md", "src/main.cpp"], "maintainer", "medium", 1),
            (["docs/internal/guide.md"], "maintainer", "medium", 1),
            (["docs/internal/ci/task.yml"], "maintainer", "high", 2),
        ]
        for paths, author, tier, required in cases:
            with self.subTest(paths=paths, author=author):
                risk = classify_risk([{"path": path} for path in paths], POLICY, author)
                self.assertEqual((risk["tier"], risk["required_approvals"]), (tier, required))
    # test_path_tier_and_author_minimum：高风险与敏感路径优先，作者只影响审批人数。

    def test_policy_rejects_duplicate_identities(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "policy.json"
            path.write_text(json.dumps({**POLICY, "reviewers": ["Alice", "alice"]}), encoding="utf-8")
            with self.assertRaises(InputError):
                load_risk_policy(str(path), "maintainer")
    # test_policy_rejects_duplicate_identities：策略不能把同一个人算成两名审批人。


@unittest.skipIf(build_review_graph is None, "需要项目虚拟环境中的图和模型依赖")
class ApprovalTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self._root = Path(temporary.name)
        self._repo = self._root / "contract"
        create_contract_demo(self._repo)
        self._policy = self._root / "policy.json"
        self._policy.write_text(json.dumps(POLICY), encoding="utf-8")
        self._submission = self._root / "submission.json"
    # setUp：准备 Git 样例、策略和隔离的审批记录目录。

    def _invoke(self, *args: str) -> tuple[int, dict]:
        output = io.StringIO()
        with patch("sys.argv", ["code_review", *args]), redirect_stdout(output), redirect_stderr(io.StringIO()):
            code = main()
        return code, json.loads(output.getvalue()) if output.getvalue() else {}
    # _invoke：调用真实 CLI 并读取退出码和 JSON 摘要。

    def _start(self, *, candidate: bool = False, head: str = "plain-head", author: str = "visitor") -> tuple[int, dict]:
        def complete(messages, tools=None):
            if "本工作者的审查侧重点" in messages[0]["content"]:
                return response(findings=[CANDIDATE] if candidate else [])
            if candidate:
                return vote_response("confirmed", [LABEL_EVIDENCE])
            return {**response(), "raw_response": '{"queries":[],"reason":"离线测试"}'}
        # complete：注入通过或包含开放候选的机器结果。

        client = Mock(model_name="offline", complete=Mock(side_effect=complete))
        flags = ["--human-review", "--non-interactive"] if candidate else []
        with patch.dict("os.environ", {"DEEPSEEK_API_KEY": "offline"}), \
                patch("code_review.model.DeepSeekReviewer", return_value=client):
            return self._invoke("--repo", str(self._repo), "--base", "plain-base", "--head", head,
                                "--intent", CHANGE_INTENT, "--review-pipeline", "--risk-policy", str(self._policy),
                                "--author", author, "--reports-dir", str(self._root / "reports"), *flags)
    # _start：用离线模型通过主图创建真实审批运行。

    def _submit(self, result: dict, reviewer: str, **updates) -> tuple[int, dict]:
        approval = result["approval"]
        self._submission.write_text(json.dumps({
            "review_id": approval["review_id"], "head_sha": approval["head_sha"],
            "reviewer": reviewer, "reason": "已核对变更", **updates,
        }), encoding="utf-8")
        directory = Path(result["report_paths"]["json"]).parent
        with patch.dict("os.environ", {"DEEPSEEK_API_KEY": ""}):
            return self._invoke("--review-approval", str(directory), "--approval-file", str(self._submission))
    # _submit：通过独立入口提交审批，恢复阶段无需模型密钥。

    def test_distinct_approvers_and_stale_versions(self) -> None:
        code, result = self._start()
        self.assertEqual(code, 3)
        self.assertEqual(result["approval"]["remaining_approvals"], 2)
        self.assertEqual(self._submit(result, "alice", head_sha="older")[0], 2)
        self.assertEqual(self._submit(result, "unknown")[0], 2)
        code, first = self._submit(result, "Alice")
        self.assertEqual(code, 3)
        self.assertEqual(first["remaining_approvals"], 1)
        self.assertEqual(self._submit(result, "alice"), (3, first))
        self.assertEqual(self._submit(result, "alice", reason="不同的决定")[0], 2)
        code, approved = self._submit(result, "bob")
        self.assertEqual(code, 0)
        self.assertEqual(approved["status"], "approved")
        self.assertEqual(approved["review_gate"]["status"], "passed")
        self.assertEqual([item["reviewer"] for item in approved["approvals"]], ["alice", "bob"])
        _, another = self._start(head="guarded-head")
        self.assertNotEqual(another["approval"]["head_sha"], approved["head_sha"])
        self.assertEqual(another["approval"]["approvals"], [])
    # test_distinct_approvers_and_stale_versions：真实 CLI 只计算同一固定提交的不同人员。

    @unittest.skipIf(start_human_review is None, "需要 SQLite 检查点依赖")
    def test_candidate_resolution_does_not_count_as_approval(self) -> None:
        code, result = self._start(candidate=True, author="maintainer")
        self.assertEqual(code, 3)
        self.assertEqual(self._submit(result, "alice")[0], 2)
        human = result["human_review"]
        path = self._root / "decisions.json"
        path.write_text(json.dumps({
            "review_id": human["review_id"], "head_sha": human["head_sha"], "reviewer": "alice",
            "decisions": [{"finding_id": "F0001", "action": "reject", "reason": "离线反例"}],
        }), encoding="utf-8")
        directory = Path(result["report_paths"]["json"]).parent
        code, resumed = self._invoke("--resume-human-review", str(directory), "--decisions", str(path))
        self.assertEqual(code, 3)
        self.assertEqual(resumed["approval"]["approvals"], [])
        self.assertEqual(resumed["review_gate"]["blockers"], [
            {"source": "human_approval", "reason": "missing_approvals", "remaining": 1},
        ])
        self.assertEqual(self._submit(result, "alice")[0], 0)
    # test_candidate_resolution_does_not_count_as_approval：处理候选后仍需显式批准整个提交。
