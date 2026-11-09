"""用人工模型响应和真实 Git 提交验收发现与投票的主图。"""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
from threading import Barrier
import unittest
from unittest.mock import Mock, patch

from code_review.__main__ import main
from code_review.gate import evaluate_review_gate
from code_review.reports import create_report_dir
from contract_fixture import CHANGE_INTENT, create_contract_demo
from test_parallel_review import CANDIDATE, response

try:
    from code_review.evidence_check import PLAN_PROMPT
    from code_review.model import ModelCallError
    from code_review.parallel import WORKER_FOCUS
    from code_review.review_graph import build_review_graph
    from code_review.verification import load_verification_input
except ModuleNotFoundError as exc:
    if exc.name not in {"langgraph", "langchain_deepseek"}:
        raise
    build_review_graph = None


LABEL_EVIDENCE = {"version": "head", "path": "label.cpp", "start_line": 6, "end_line": 6, "quote": "    return nullptr;"}
CALLER_LOOKUP = {"id": "caller", "name": "read_code", "args": {"path": "caller.cpp"}}


def vote_response(status: str, evidence: list | None = None, *, reason: str = "离线测试判定") -> dict:
    """构造一条离线复核响应。"""
    return {**response(), "raw_response": json.dumps({
        "verification_status": status, "reason": reason, "evidence": evidence or [],
    })}
# vote_response：生成模拟模型票，不代表真实模型结论。


class ReviewGateTests(unittest.TestCase):
    def setUp(self) -> None:
        phase = {"head_sha": "current", "status": "completed"}
        self._state = {
            "head_sha": "current", "changed_files": ["label.cpp"],
            "discovery": phase, "voting": {**phase, "status": "not_run"},
            "security_gate": {"head_sha": "current", "status": "passed", "blockers": []},
            "check_gate": {"head_sha": "current", "status": "passed", "blockers": []},
        }
    # setUp：准备同一提交的三类通过证据。

    def test_required_results_must_exist_and_match_head(self) -> None:
        expected = (
            ("discovery", "ordinary_review"), ("voting", "ordinary_review"),
            ("security_gate", "security_review"), ("check_gate", "automated_checks"),
        )
        for field, source in expected:
            for reason in ("missing", "head_mismatch"):
                with self.subTest(field=field, reason=reason):
                    state = self._state.copy()
                    if reason == "missing":
                        del state[field]
                    else:
                        state[field] = {**state[field], "head_sha": "previous"}
                    gate = evaluate_review_gate(state, require_security=True, require_checks=True)["review_gate"]
                    self.assertEqual(gate["status"], "blocked")
                    self.assertEqual(gate["blockers"][0]["source"], source)
                    self.assertEqual(gate["blockers"][0]["reason"], reason)
    # test_required_results_must_exist_and_match_head：缺失或旧提交的必需证据无法放行。

    def test_gate_collects_blockers_from_all_components(self) -> None:
        state = {
            **self._state, "candidates": [{"id": "F0001"}, {"id": "F0002"}],
            "voting": {**self._state["voting"], "status": "completed"},
            "findings": [{"id": "F0001"}], "uncertain_findings": [{"id": "F0002"}],
            "security_gate": {**self._state["security_gate"], "status": "blocked",
                              "blockers": [{"reason": "open_finding", "finding_id": "S0001"}]},
            "check_gate": {**self._state["check_gate"], "status": "blocked",
                           "blockers": [{"reason": "failed", "check": "tests"}]},
        }
        gate = evaluate_review_gate(state, require_security=True, require_checks=True)["review_gate"]
        self.assertEqual(gate["status"], "blocked")
        self.assertEqual(gate["blockers"], [
            {"source": "ordinary_review", "reason": "open_finding", "finding_id": "F0001"},
            {"source": "ordinary_review", "reason": "unresolved_finding", "finding_id": "F0002"},
            {"source": "security_review", "reason": "open_finding", "finding_id": "S0001"},
            {"source": "automated_checks", "reason": "failed", "check": "tests"},
        ])
    # test_gate_collects_blockers_from_all_components：同时保留所有阻塞来源和可定位的标识。

    def test_passing_and_unselected_components_are_distinct(self) -> None:
        gate = evaluate_review_gate(self._state, require_security=True, require_checks=True)["review_gate"]
        self.assertEqual(gate["status"], "passed")
        self.assertEqual(gate["components"], dict.fromkeys(("ordinary_review", "security_review", "automated_checks"), "passed"))
        gate = evaluate_review_gate(self._state, require_security=False, require_checks=False)["review_gate"]
        self.assertEqual(gate["components"], {
            "ordinary_review": "passed", "security_review": "not_required", "automated_checks": "not_required",
        })
    # test_passing_and_unselected_components_are_distinct：未启用的分支有明确状态。


@unittest.skipIf(build_review_graph is None, "需要项目虚拟环境中的图和模型依赖")
class ReviewPipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        """创建真实提交和临时报告目录。"""
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls._root = Path(temporary.name)
        cls._repo = cls._root / "contract"
        create_contract_demo(cls._repo)
    # setUpClass：准备有保护和无保护的真实 Git 样例。

    def _run(self, complete, group: str = "plain") -> dict:
        """通过主图执行发现与投票并返回报告状态。"""
        client = Mock(model_name="offline", complete=Mock(side_effect=complete))
        directory = create_report_dir(self._root / "reports")
        return build_review_graph(client, directory, voting=True).invoke({
            "repo": str(self._repo), "base": f"{group}-base", "head": f"{group}-head", "intent": CHANGE_INTENT,
        })
    # _run：在一个主图调用内验证候选跨阶段传递。

    def test_workers_find_and_two_independent_votes_confirm(self) -> None:
        """真实工具证据和两个同向票确认一条汇总候选。"""
        first_votes = Barrier(3, timeout=10)

        def complete(messages, tools):
            """发现候选后，让三张票同步开始独立查阅。"""
            system = messages[0]["content"]
            if "本工作者的审查侧重点" in system:
                return response(findings=[CANDIDATE])
            material = json.loads(messages[1]["content"])
            self.assertEqual(material["candidate"], CANDIDATE)
            self.assertEqual(material["coverage"], "changed_files_only")
            if len(messages) == 2:
                ballot_index = first_votes.wait()
                return response(calls=[{**CALLER_LOOKUP, "id": f"caller-{ballot_index}"}])
            self.assertEqual([item["role"] for item in messages], ["system", "user", "assistant", "tool"])
            excerpt = json.loads(messages[-1]["content"])
            self.assertEqual(excerpt["commit_sha"], material["head_sha"])
            line = next(item for item in excerpt["lines"] if item["line"] == 7)
            self.assertIn("std::strlen(load_label(custom))", line["text"])
            if messages[-1]["tool_call_id"] == "caller-0":
                return vote_response("uncertain")
            return vote_response("confirmed", [
                {"version": "head", "path": "caller.cpp", "start_line": 7, "end_line": 7, "quote": line["text"]},
            ])
        # complete：检查投票者并发启动和独立工具历史，生成两票确认和一票不确定。

        result = self._run(complete)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["discovery"]["model_attempts"], 2)
        self.assertEqual(result["voting"]["model_attempts"], 6)
        self.assertEqual(result["model_attempts"], 8)
        self.assertEqual(result["tool_attempts"], 3)
        self.assertEqual(result["usage"]["total_tokens"], 200)
        self.assertEqual(result["findings"][0]["verification_status"], "confirmed")
        self.assertEqual(result["candidates"][0]["verification_status"], "unverified")
        self.assertEqual(len(result["candidates"][0]["sources"]), 2)
        record = result["verifications"][0]
        self.assertEqual(record["vote_counts"], {"confirmed": 2, "rejected": 0, "uncertain": 1})
        self.assertEqual(len(record["evidence"]), 1)
        self.assertEqual(len(record["votes"]), 3)
        initial_messages = [vote["model_history"][0]["messages"] for vote in record["votes"]]
        self.assertEqual(initial_messages, [initial_messages[0]] * 3)
        saved = json.loads(Path(result["report_paths"]["json"]).read_text(encoding="utf-8"))
        self.assertEqual(saved["verifications"], result["verifications"])
        self.assertEqual(saved["review_gate"]["head_sha"], saved["head_sha"])
        self.assertEqual(saved["review_gate"]["blockers"], [
            {"source": "ordinary_review", "reason": "open_finding", "finding_id": "F0001"},
        ])
        self.assertIn("投票规则", Path(result["report_paths"]["markdown"]).read_text(encoding="utf-8"))
    # test_workers_find_and_two_independent_votes_confirm：验收主图接线、并发、阈值与报告留痕。

    def test_panel_rejects_and_original_candidate_can_be_replayed(self) -> None:
        """人工候选在有保护版本被驳回，仍可单独复核。"""
        def complete(messages, tools):
            """发现分支提交人工误报，复核者读取保护逻辑。"""
            if "本工作者的审查侧重点" in messages[0]["content"]:
                return response(findings=[CANDIDATE])
            if len(messages) == 2:
                return response(calls=[CALLER_LOOKUP])
            code = json.loads(messages[-1]["content"])["lines"]
            self.assertTrue(any("if (label == nullptr)" in line["text"] for line in code))
            return vote_response("rejected", [
                {"version": "head", "path": "caller.cpp", "start_line": 9, "end_line": 9, "quote": "        return 0;"},
            ])
        # complete：用真实 Git 查阅结果验证反例路径。

        result = self._run(complete, group="guarded")
        self.assertEqual(result["findings"], [])
        self.assertEqual(result["rejected_findings"][0]["id"], "F0001")
        self.assertEqual(result["review_gate"]["status"], "passed")
        self.assertEqual(result["verifications"][0]["vote_counts"]["rejected"], 3)
        replay = load_verification_input({"source_report": result["report_paths"]["json"], "finding_ids": ["F0001"]})
        self.assertEqual(replay["candidates"], result["candidates"])
        self.assertEqual(replay["snapshot"]["head_sha"], result["head_sha"])
    # test_panel_rejects_and_original_candidate_can_be_replayed：验收驳回结果及原候选独立复核入口。

    def test_evidence_fallback_candidate_reaches_panel(self) -> None:
        """补查候选只有一票找到调用点时，另两票证据不足应保留未决。"""
        first_votes = iter([
            response(calls=[CALLER_LOOKUP]),
            vote_response("uncertain", reason="还没有调用点证据"),
            vote_response("uncertain", reason="只看到空指针返回，实际使用方式待查"),
        ])

        def complete(messages, tools=None):
            """初审都为空，补查产出候选，只有一名复核者查证调用点。"""
            system = messages[0]["content"]
            if "本工作者的审查侧重点" in system:
                return response()
            if system.startswith(PLAN_PROMPT):
                return {**response(), "raw_response": json.dumps({"queries": ["load_label"], "reason": "检查调用方"})}
            if tools is None:
                material = json.loads(messages[1]["content"])
                self.assertTrue(material["search_results"])
                return response(findings=[CANDIDATE])
            if len(messages) == 2:
                return next(first_votes)
            excerpt = json.loads(messages[-1]["content"])
            line = next(item for item in excerpt["lines"] if item["line"] == 7)
            return vote_response("confirmed", [
                {"version": "head", "path": "caller.cpp", "start_line": 7, "end_line": 7, "quote": line["text"]},
            ])
        # complete：模拟一票有据确认和两票因证据不足而未决。

        result = self._run(complete)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["model_attempts"], 8)
        self.assertEqual(result["candidates"][0]["sources"][0]["worker"], "evidence_check")
        self.assertEqual(result["findings"], [])
        self.assertEqual(result["uncertain_findings"][0]["id"], "F0001")
        self.assertEqual(result["review_gate"]["blockers"], [
            {"source": "ordinary_review", "reason": "unresolved_finding", "finding_id": "F0001"},
        ])
        self.assertEqual(result["verifications"][0]["vote_counts"], {"confirmed": 1, "rejected": 0, "uncertain": 2})
    # test_evidence_fallback_candidate_reaches_panel：验证两张缺少证据的票不会形成驳回多数。

    def test_failed_and_invalid_votes_cannot_create_majority(self) -> None:
        """服务错误与无效引文都不能计入确认阈值。"""
        vote_results = iter([
            vote_response("confirmed", [LABEL_EVIDENCE]),
            ModelCallError("模拟复核服务失败"),
            vote_response("confirmed", [{**LABEL_EVIDENCE, "quote": "不存在的代码"}]),
        ])

        def complete(messages, tools):
            """让三个复核者分别返回有效票、服务错误和伪造引用。"""
            system = messages[0]["content"]
            if "本工作者的审查侧重点" in system:
                if WORKER_FOCUS["resource_contract"] in system:
                    raise ModelCallError("模拟发现分支失败")
                return response(findings=[CANDIDATE])
            result = next(vote_results)
            if isinstance(result, ModelCallError):
                raise result
            return result
        # complete：生成部分发现失败和两张无效复核票。

        result = self._run(complete)
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["discovery"]["status"], "incomplete")
        self.assertEqual(result["voting"]["status"], "incomplete")
        self.assertEqual(result["findings"], [])
        self.assertEqual(result["verifications"][0]["vote_counts"], {"confirmed": 1, "rejected": 0, "uncertain": 2})
        self.assertEqual(len(result["errors"]), 3)
    # test_failed_and_invalid_votes_cannot_create_majority：验证错误留档、阈值和局部发现结果。

    def test_budget_reserves_two_panels_and_preserves_other_candidates(self) -> None:
        """高严重性候选优先组票，余项未决且整轮调用有界。"""
        findings = [{**CANDIDATE, "severity": "low"}, CANDIDATE, {**CANDIDATE, "title": "另一条高严重性候选"}]

        def complete(messages, tools):
            """模拟达到发现和复核工具预算的工作者。"""
            if "本工作者的审查侧重点" in messages[0]["content"]:
                if len(messages) != 2:
                    return response(findings=findings)
                count = 3
            else:
                count = 2
            return response(calls=[{**CALLER_LOOKUP, "id": str(index)} for index in range(count)])
        # complete：持续申请工具，检查最后一轮和候选额度不会越界。

        result = self._run(complete)
        self.assertEqual(result["model_attempts"], 22)
        self.assertEqual(result["tool_attempts"], 30)
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(len(result["uncertain_findings"]), 3)
        self.assertEqual(result["verifications"][0]["votes"], [])
        self.assertIn("额度", result["verifications"][0]["reason"])
        self.assertEqual([len(item["votes"]) for item in result["verifications"]], [0, 3, 3])
    # test_budget_reserves_two_panels_and_preserves_other_candidates：验收两阶段预算及未组票候选保留。

    def test_cli_skips_voting_for_empty_discovery(self) -> None:
        """CLI 生成零候选报告并显示复核小组未启动。"""
        def complete(messages, tools=None):
            """两路各查阅后结束，零候选时无需补查或投票。"""
            self.assertIn("本工作者的审查侧重点", messages[0]["content"])
            return response(calls=[CALLER_LOOKUP]) if len(messages) == 2 else response()
        # complete：模拟有证据的零候选结果。

        client = Mock(model_name="offline", complete=Mock(side_effect=complete))
        for head, status, attempts in (("guarded-head", "completed", 4), ("guarded-base", "no_changes", 0)):
            with self.subTest(head=head):
                argv = ["code_review", "--repo", str(self._repo), "--base", "guarded-base", "--head", head,
                        "--intent", CHANGE_INTENT, "--review-pipeline", "--reports-dir", str(self._root / "cli-reports")]
                output = io.StringIO()
                with patch("sys.argv", argv), patch.dict("os.environ", {"DEEPSEEK_API_KEY": "OFFLINE_SECRET"}), \
                        patch("code_review.model.DeepSeekReviewer", return_value=client), \
                        redirect_stdout(output), redirect_stderr(io.StringIO()):
                    self.assertEqual(main(), 0)
                summary = json.loads(output.getvalue())
                self.assertEqual(summary["status"], status)
                self.assertEqual(summary["voting"]["status"], "not_run")
                self.assertEqual(summary["voting"]["model_attempts"], 0)
                self.assertEqual(summary["findings"], [])
                self.assertEqual(summary["model_attempts"], attempts)
    # test_cli_skips_voting_for_empty_discovery：验证实际命令行入口和零候选跳过逻辑。
