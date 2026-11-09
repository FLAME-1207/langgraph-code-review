"""用真实提交与离线模型响应验收独立安全分支。"""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import Mock, patch

from code_review.__main__ import main
from code_review.reports import create_report_dir
from code_review.security import SECURITY_PROMPT, SECURITY_VERIFICATION_PROMPT
from security_fixture import CHANGE_INTENT, FIXED, UNSAFE_LINE, create_security_demo
from test_parallel_review import build_review_graph, response
from test_review_pipeline import vote_response

if build_review_graph is not None:
    from code_review.model import ModelCallError


FINDING = {
    "title": "命令行标签进入 shell", "path": "label.cpp", "start_line": 6, "end_line": 6,
    "severity": "high", "origin": "introduced", "trigger": "main.cpp 第8行传入外部 argv[1]",
    "impact": "调用者可通过标签改变 shell 命令", "evidence": UNSAFE_LINE, "suggested_fix": "直接输出标签文本",
}
LOOKUP = {"id": "caller", "name": "read_code", "args": {"path": "main.cpp", "version": "head"}}
LABEL_QUOTE = {"version": "head", "path": "label.cpp", "start_line": 6, "end_line": 6, "quote": UNSAFE_LINE}
CALLER_QUOTE = {"version": "head", "path": "main.cpp", "start_line": 8, "end_line": 8,
                "quote": "        print_label(argv[1]);"}
FIXED_QUOTE = {**LABEL_QUOTE, "quote": FIXED.splitlines()[5]}


@unittest.skipIf(build_review_graph is None, "需要项目虚拟环境中的图和模型依赖")
class SecurityReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls._root = Path(temporary.name)
        cls._repo = cls._root / "security"
        create_security_demo(cls._repo)
    # setUpClass：准备独立的安全评审提交与报告目录。

    def _run(self, complete, base="security-base", head="security-unsafe") -> dict:
        client = Mock(model_name="offline", complete=Mock(side_effect=complete))
        directory = create_report_dir(self._root / "reports")
        return build_review_graph(client, directory, voting=True, security=True).invoke({
            "repo": str(self._repo), "base": base, "head": head, "intent": CHANGE_INTENT,
        })
    # _run：调用真实父图，注入离线模型响应。

    def test_parallel_security_blocks_with_evidence_and_passing_checks(self) -> None:
        first_requests = Barrier(3, timeout=10)

        def complete(messages, tools=None):
            system = messages[0]["content"]
            if system.startswith(SECURITY_VERIFICATION_PROMPT):
                if len(messages) == 2:
                    return response(calls=[LOOKUP])
                self.assertEqual(json.loads(messages[-1]["content"])["path"], "main.cpp")
                return vote_response("confirmed", [LABEL_QUOTE, CALLER_QUOTE], reason="参数会被传给 shell")
            if not tools:
                return {**response(), "raw_response": '{"queries":[],"reason":"离线测试"}'}
            if len(messages) == 2:
                first_requests.wait()
                self.assertNotIn("candidate", json.loads(messages[1]["content"]))
                if system.startswith(SECURITY_PROMPT):
                    return response(calls=[LOOKUP])
                return response()
            self.assertTrue(system.startswith(SECURITY_PROMPT))
            excerpt = json.loads(messages[-1]["content"])
            self.assertEqual(excerpt["commit_sha"], json.loads(messages[1]["content"])["head_sha"])
            self.assertTrue(any("print_label(argv[1]);" in line["text"] for line in excerpt["lines"]))
            return response(findings=[FINDING])
        # complete：用屏障验证三路同时启动，安全会话独立获取调用方证据。

        client = Mock(model_name="offline", complete=Mock(side_effect=complete))
        config = self._root / "checks.json"
        config.write_text(json.dumps({
            "build": [[sys.executable, "-c", "print('build')"]],
            "tests": [[sys.executable, "-c", "print('tests')"]],
        }), encoding="utf-8")
        argv = ["code_review", "--repo", str(self._repo), "--base", "security-base", "--head", "security-unsafe",
                "--intent", CHANGE_INTENT, "--review-pipeline", "--security-review", "--checks-config", str(config),
                "--reports-dir", str(self._root / "reports")]
        output = io.StringIO()
        with patch("sys.argv", argv), redirect_stdout(output), redirect_stderr(io.StringIO()), \
                patch.dict("os.environ", {"DEEPSEEK_API_KEY": "offline"}), \
                patch("code_review.model.DeepSeekReviewer", return_value=client):
            self.assertEqual(main(), 3)
        summary = json.loads(output.getvalue())
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(summary["check_gate"]["status"], "passed")
        self.assertEqual(summary["findings"], [])
        self.assertEqual(summary["security_review"]["model_attempts"], 2)
        self.assertEqual(summary["security_review"]["voting"]["model_attempts"], 6)
        self.assertEqual(summary["security_review"]["findings"][0]["verification_status"], "confirmed")
        self.assertEqual(summary["security_gate"]["blockers"], [{"reason": "open_finding", "finding_id": "S0001"}])
        self.assertEqual(summary["review_gate"]["components"], {
            "ordinary_review": "passed", "security_review": "blocked", "automated_checks": "passed",
        })
        self.assertEqual(summary["review_gate"]["blockers"], [
            {"source": "security_review", "reason": "open_finding", "finding_id": "S0001"},
        ])
        saved = json.loads(Path(summary["report_paths"]["json"]).read_text(encoding="utf-8"))
        self.assertEqual(saved["security_gate"]["head_sha"], saved["head_sha"])
        self.assertEqual(saved["review_gate"], summary["review_gate"])
        self.assertEqual(saved["security_review"]["tool_trace"][0]["result"]["commit_sha"], saved["head_sha"])
        record = saved["security_review"]["verifications"][0]
        self.assertEqual(record["vote_counts"]["confirmed"], 3)
        for vote in record["votes"]:
            self.assertEqual(vote["tool_trace"][0]["result"]["commit_sha"], saved["head_sha"])
        markdown = Path(summary["report_paths"]["markdown"]).read_text(encoding="utf-8")
        self.assertIn("S0001", markdown)
        self.assertIn("确认 3 票", markdown)
        self.assertIn("统一门禁　`blocked`", markdown)
    # test_parallel_security_blocks_with_evidence_and_passing_checks：验证独立并发、固定证据、报告汇合及阻塞退出。

    def test_fixed_and_empty_diffs_have_distinct_states(self) -> None:
        def complete(messages, tools=None):
            if tools:
                return response()
            return {**response(), "raw_response": '{"queries":[],"reason":"离线测试"}'}
        # complete：模拟修复版本审查完成且无候选。

        result = self._run(complete, "security-unsafe", "security-fixed")
        self.assertEqual(result["security_gate"]["status"], "passed")
        self.assertEqual(result["review_gate"]["status"], "passed")
        self.assertEqual(result["security_review"]["model_attempts"], 1)
        unexpected = Mock(side_effect=AssertionError("无差异不应调用模型"))
        result = self._run(unexpected, "security-fixed", "security-fixed")
        self.assertEqual(result["security_review"]["status"], "no_changes")
        self.assertEqual(result["security_review"]["model_attempts"], 0)
        self.assertEqual(result["security_gate"]["status"], "not_applicable")
        self.assertEqual(result["review_gate"]["status"], "not_applicable")
        unexpected.assert_not_called()
    # test_fixed_and_empty_diffs_have_distinct_states：区分评审通过与无变更无需评审。

    def test_failed_or_exhausted_security_review_blocks(self) -> None:
        for expected in ("failed", "incomplete"):
            def complete(messages, tools=None):
                if messages[0]["content"].startswith(SECURITY_PROMPT):
                    if expected == "failed":
                        raise ModelCallError("离线模拟服务失败")
                    return response(calls=[LOOKUP])
                if tools:
                    return response()
                return {**response(), "raw_response": '{"queries":[],"reason":"离线测试"}'}
            # complete：模拟安全分支请求失败或持续查阅耗尽预算。

            with self.subTest(expected=expected):
                result = self._run(complete)
                self.assertEqual(result["status"], "completed")
                self.assertEqual(result["security_gate"]["status"], "blocked")
                self.assertEqual(result["security_gate"]["blockers"], [{"reason": expected}])
                self.assertEqual(result["security_review"]["model_attempts"], 1 if expected == "failed" else 3)
                self.assertEqual(result["security_review"]["tool_attempts"], 0 if expected == "failed" else 2)
    # test_failed_or_exhausted_security_review_blocks：区分失败和未完成，防止两者被当作零候选通过。

    def test_security_rejection_clears_only_reviewed_candidates(self) -> None:
        candidate = {**FINDING, "evidence": FIXED_QUOTE["quote"]}
        for excess in (False, True):
            candidates = [candidate]
            if excess:
                candidates = [{**candidate, "title": "额度外的候选", "severity": "low"},
                              candidate, {**candidate, "title": "另一条高严重性候选"}]

            def complete(messages, tools=None):
                system = messages[0]["content"]
                if system.startswith(SECURITY_PROMPT):
                    return response(findings=candidates)
                if system.startswith(SECURITY_VERIFICATION_PROMPT):
                    return vote_response("rejected", [FIXED_QUOTE], reason="标签只写入 stdout，不会进入 shell")
                if tools:
                    return response()
                return {**response(), "raw_response": '{"queries":[],"reason":"离线测试"}'}
            # complete：在修复提交上模拟误报，使用直接输出的源码作为反证。

            with self.subTest(excess=excess):
                result = self._run(complete, "security-unsafe", "security-fixed")
                security = result["security_review"]
                self.assertEqual(security["findings"], [])
                self.assertEqual(security["verification_summary"], {
                    "confirmed": 0, "rejected": 2 if excess else 1, "uncertain": int(excess),
                })
                self.assertEqual(security["voting"]["model_attempts"], 6 if excess else 3)
                self.assertEqual(result["security_gate"]["status"], "blocked" if excess else "passed")
                if excess:
                    self.assertEqual(security["verifications"][0]["votes"], [])
                    self.assertEqual(result["security_gate"]["blockers"], [
                        {"reason": "unresolved_finding", "finding_id": "S0001"},
                    ])
                else:
                    self.assertEqual(result["security_gate"]["blockers"], [])
    # test_security_rejection_clears_only_reviewed_candidates：有反证的候选解除阻塞，超出预算的候选保留。

    def test_invalid_rejection_evidence_leaves_security_candidate_open(self) -> None:
        def complete(messages, tools=None):
            system = messages[0]["content"]
            if system.startswith(SECURITY_PROMPT):
                return response(findings=[FINDING])
            if system.startswith(SECURITY_VERIFICATION_PROMPT):
                return vote_response("rejected", [CALLER_QUOTE])
            if tools:
                return response()
            return {**response(), "raw_response": '{"queries":[],"reason":"离线测试"}'}
        # complete：模拟复核者引用本轮未查阅的调用方源码。

        result = self._run(complete)
        security = result["security_review"]
        self.assertEqual(security["verification_summary"]["uncertain"], 1)
        self.assertEqual(security["verifications"][0]["vote_counts"], {"confirmed": 0, "rejected": 0, "uncertain": 3})
        self.assertEqual(result["security_gate"]["blockers"], [{"reason": "unresolved_finding", "finding_id": "S0001"}])
    # test_invalid_rejection_evidence_leaves_security_candidate_open：无效引文不能形成驳回，多数无效票仍阻塞。
