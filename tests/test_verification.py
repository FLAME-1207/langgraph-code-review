"""用人工候选和响应验证独立复核，Git 源码与 LangGraph 调度为真实执行。"""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from hashlib import sha256
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from code_review.__main__ import main
from code_review.git_input import InputError, prepare_review
from code_review.reports import create_report_dir
from contract_fixture import CHANGE_INTENT, create_contract_demo

try:
    from code_review.model import ModelCallError
    from code_review.verification import build_verification_graph
except ModuleNotFoundError as exc:
    if exc.name not in {"langgraph", "langchain_deepseek"}:
        raise
    build_verification_graph = None


FINDING = {
    "id": "F0001", "verification_status": "unverified", "title": "未保护的 strlen 调用",
    "path": "label.cpp", "start_line": 6, "end_line": 6, "severity": "high", "origin": "introduced",
    "trigger": "label_length(false) 调用路径", "impact": "空指针传入 strlen", "evidence": "    return nullptr;",
    "suggested_fix": "调用方先判空",
}


def response(verdict: dict | None = None, *, calls: list | None = None) -> dict:
    """构造人工复核响应或标准工具请求。"""
    return {
        "raw_response": "" if calls else json.dumps(verdict), "finish_reason": "tool_calls" if calls else "stop",
        "model": "offline", "requested_model": "offline", "model_elapsed_seconds": 0.1,
        "usage": {"input_tokens": 20, "output_tokens": 5, "total_tokens": 25},
        "tool_calls": calls or [], "invalid_tool_calls": [],
    }
# response：提供可控的离线复核协议，不代表真实模型质量。


@unittest.skipIf(build_verification_graph is None, "需要项目虚拟环境中的图和模型依赖")
class VerificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        """建立两组固定 Git 样例供只读复核使用。"""
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls._root = Path(temp.name)
        cls._repo = cls._root / "contract"
        create_contract_demo(cls._repo)
    # setUpClass：创建包含直接调用和受保护调用的真实提交。

    def setUp(self) -> None:
        """为每个测试创建独立的来源报告和运行目录。"""
        temp = tempfile.TemporaryDirectory(dir=self._root)
        self.addCleanup(temp.cleanup)
        self._case = Path(temp.name)
        self._source = self._case / "source.json"
    # setUp：隔离每次测试的输入报告与输出文件。

    def _source_report(self, group: str = "plain", findings: list | None = None) -> dict:
        """写入明确属于人工构造的候选报告。"""
        report = {
            **prepare_review(self._repo, f"{group}-base", f"{group}-head", CHANGE_INTENT),
            "review_id": "manual-test-fixture", "findings": [deepcopy(FINDING)] if findings is None else findings,
            "conversation": [{"role": "assistant", "content": "DO_NOT_COPY_DISCOVERY_HISTORY"}],
            "source_context": [{"head_content": "FORGED_SOURCE"}],
        }
        self._source.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
        return report
    # _source_report：构造人工候选，同时放入不应传给复核者的历史和伪造源码。

    def _run(self, complete, finding_ids=None) -> dict:
        """用注入响应运行真实复核图。"""
        client = Mock(model_name="offline", complete=Mock(side_effect=complete))
        directory = create_report_dir(self._case / "reports")
        return build_verification_graph(client, directory).invoke({
            "source_report": str(self._source), "finding_ids": finding_ids,
        })["snapshot"]
    # _run：执行从读取报告到保存复核结果的完整图。

    def test_real_lookup_confirms_and_rejects_with_fresh_context(self) -> None:
        """同一人工候选在不同调用约束下分别确认和驳回。"""
        (self._repo / "caller.cpp").write_text("dirty worktree must be ignored\n", encoding="utf-8")
        def complete(messages, tools):
            """每次新会话先查询，最终结论按收到的实际调用代码决定。"""
            self.assertTrue(tools)
            text = json.dumps(messages)
            self.assertNotIn("DO_NOT_COPY_DISCOVERY_HISTORY", text)
            self.assertNotIn("FORGED_SOURCE", text)
            if len(messages) == 2:
                self.assertEqual(json.loads(messages[1]["content"])["candidate"]["trigger"], FINDING["trigger"])
                return response(calls=[{"id": "search", "name": "search_code", "args": {"query": "load_label"}}])
            result = json.loads(messages[-1]["content"])
            caller = [line["text"] for hit in result["hits"] if hit["path"] == "caller.cpp" for line in hit["lines"]]
            protected = any("if (label == nullptr)" in line for line in caller)
            quote = "        return 0;" if protected else "    return std::strlen(load_label(custom));"
            return response({
                "verification_status": "rejected" if protected else "confirmed", "reason": "依据本轮调用点源码",
                "evidence": [{"version": "head", "path": "caller.cpp", "start_line": 9 if protected else 7,
                              "end_line": 9 if protected else 7, "quote": quote}],
            })
        # complete：用实际搜索返回的源码驱动人工结论，检查新会话没有继承发现历史。

        for group, expected in (("plain", "confirmed"), ("guarded", "rejected")):
            with self.subTest(group=group):
                source = self._source_report(group)
                original = self._source.read_bytes()
                result = self._run(complete)
                verdict = result["verifications"][0]
                self.assertEqual(verdict["verification_status"], expected)
                self.assertEqual(verdict["evidence"][0]["commit_sha"], source["head_sha"])
                self.assertEqual(result["status"], "completed")
                self.assertEqual(result["coverage"], "changed_files_and_retrieved_context")
                self.assertEqual(result["model_attempts"], 2)
                self.assertEqual(result["tool_attempts"], 1)
                self.assertEqual(result["usage"]["total_tokens"], 50)
                self.assertEqual(result["verification_summary"][expected], 1)
                self.assertEqual(len(result["findings"]), int(expected == "confirmed"))
                self.assertEqual(result["source_report_sha256"], sha256(original).hexdigest())
                self.assertEqual(self._source.read_bytes(), original)
                saved = json.loads(Path(result["report_paths"]["json"]).read_text(encoding="utf-8"))
                self.assertTrue(saved["verifications"][0]["model_history"])
                markdown = Path(result["report_paths"]["markdown"]).read_text(encoding="utf-8")
                self.assertIn(verdict["evidence"][0]["quote"], markdown)
    # test_real_lookup_confirms_and_rejects_with_fresh_context：验证两类结论、引用哈希、证据隔离和原报告保留。

    def test_correct_quote_from_unseen_file_is_uncertain(self) -> None:
        """引用虽与 Git 一致，未在本轮查阅也无法获得确认结论。"""
        self._source_report()
        verdict = {"verification_status": "confirmed", "reason": "猜测调用方", "evidence": [
            {"version": "head", "path": "caller.cpp", "start_line": 7, "end_line": 7,
             "quote": "    return std::strlen(load_label(custom));"},
        ]}
        result = self._run(lambda messages, tools: response(verdict))
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["verifications"][0]["verification_status"], "uncertain")
        self.assertEqual(result["verification_summary"]["confirmed"], 0)
        self.assertTrue(result["errors"])
    # test_correct_quote_from_unseen_file_is_uncertain：禁止凭未查阅代码直接确认或驳回。

    def test_invalid_or_failed_response_preserves_candidate(self) -> None:
        """异常响应、错误引用和服务错误均保留为未决候选。"""
        self._source_report()
        invalid = {"verification_status": "confirmed", "reason": "引用错误", "evidence": [
            {"version": "head", "path": "label.cpp", "start_line": 6, "end_line": 6, "quote": "invented"},
        ]}
        for item in (response(invalid), {**response(), "raw_response": "not json"}, ModelCallError("模拟服务失败")):
            with self.subTest(response=type(item).__name__):
                complete = Mock(side_effect=item) if isinstance(item, Exception) else Mock(return_value=item)
                result = self._run(complete)
                self.assertEqual(result["status"], "incomplete")
                self.assertEqual(len(result["uncertain_findings"]), 1)
                self.assertEqual(result["model_attempts"], 1)
                self.assertEqual(result["verifications"][0]["finding_id"], "F0001")
                self.assertTrue(result["errors"])
        claimed = {"verification_status": "rejected", "reason": "工具失败后仍尝试驳回", "evidence": [
            {"version": "head", "path": "label.cpp", "start_line": 6, "end_line": 6, "quote": "    return nullptr;"},
        ]}
        complete = Mock(side_effect=[
            response(calls=[{"id": "bad", "name": "read_code", "args": {"path": "missing.cpp"}}]),
            response(claimed),
        ])
        result = self._run(complete)
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["verification_summary"]["uncertain"], 1)
        self.assertEqual(result["verifications"][0]["model_verdict"]["verification_status"], "rejected")
        self.assertTrue(result["context_gaps"])
    # test_invalid_or_failed_response_preserves_candidate：确认失败不会删除候选或误写为驳回。

    def test_per_candidate_model_and_tool_budgets(self) -> None:
        """持续查阅与过量批次按候选限额停止。"""
        self._source_report()
        for batch_size, models, tools in ((1, 3, 2), (4, 2, 4)):
            with self.subTest(batch_size=batch_size):
                calls = [{"id": str(index), "name": "read_code", "args": {"path": "caller.cpp"}} for index in range(batch_size)]
                result = self._run(lambda messages, tools: response(calls=calls))
                self.assertEqual(result["status"], "incomplete")
                self.assertEqual(result["model_attempts"], models)
                self.assertEqual(result["tool_attempts"], tools)
                self.assertEqual(result["verification_summary"]["uncertain"], 1)
    # test_per_candidate_model_and_tool_budgets：验证候选内的多轮和工具总预算。

    def test_global_budget_keeps_all_unprocessed_candidates(self) -> None:
        """总预算用完后，剩余候选都带预算原因保留。"""
        findings = [{**FINDING, "id": f"F{index:04d}"} for index in range(1, 31)]
        self._source_report(findings=findings)
        verdict = {"verification_status": "uncertain", "reason": "还需要更多上下文", "evidence": []}
        result = self._run(lambda messages, tools: response(verdict))
        self.assertEqual(result["model_attempts"], 8)
        self.assertEqual(len(result["verifications"]), 30)
        self.assertEqual(result["verification_summary"]["uncertain"], 30)
        self.assertEqual(result["status"], "incomplete")
        self.assertIn("预算", result["verifications"][-1]["reason"])
        self.assertEqual(result["usage"]["total_tokens"], 200)
        calls = [{"id": str(index), "name": "read_code", "args": {"path": "caller.cpp"}} for index in range(4)]

        def complete(messages, tools):
            """每条候选先用一批工具，再给出不确定结论。"""
            return response(calls=calls) if len(messages) == 2 else response(verdict)
        # complete：跨多条候选连续消耗工具预算，验证全局计数。

        result = self._run(complete)
        self.assertEqual(result["model_attempts"], 8)
        self.assertEqual(result["tool_attempts"], 12)
        self.assertEqual(len(result["verifications"]), 30)
    # test_global_budget_keeps_all_unprocessed_candidates：验证图能在预算耗尽后为全部候选保留未决记录。

    def test_bad_report_or_selection_makes_no_model_request(self) -> None:
        """版本名、错误证据、重复 ID 和未知选择在请求前失败。"""
        original = self._source_report()
        variants = [
            {**original, "head_sha": "plain-head"},
            {**original, "findings": [{**FINDING, "evidence": "wrong"}]},
            {**original, "findings": [FINDING, FINDING]},
            {**original, "findings": [{**FINDING, "sources": "invalid"}]},
        ]
        complete = Mock(side_effect=AssertionError("输入无效不可发起模型请求"))
        for report in variants:
            self._source.write_text(json.dumps(report), encoding="utf-8")
            with self.assertRaises(InputError):
                self._run(complete)
        self._source_report()
        with self.assertRaises(InputError):
            self._run(complete, finding_ids=["F9999"])
        complete.assert_not_called()
    # test_bad_report_or_selection_makes_no_model_request：拒绝漂移版本、错误材料和无效选择。

    def test_empty_report_makes_no_request(self) -> None:
        """空候选报告保存明确的无任务结果。"""
        self._source_report(findings=[])
        complete = Mock(side_effect=AssertionError("空候选不可调用模型"))
        result = self._run(complete)
        self.assertEqual(result["status"], "no_candidates")
        self.assertEqual(result["verifications"], [])
        self.assertEqual(result["model_attempts"], 0)
        complete.assert_not_called()
    # test_empty_report_makes_no_request：验证空报告的零成本出口。

    def test_cli_selects_one_candidate_and_reports_uncertainty(self) -> None:
        """正常 CLI 从报告挑选候选并保留不确定结论。"""
        self._source_report(findings=[FINDING, {**FINDING, "id": "F0002"}])
        verdict = {"verification_status": "uncertain", "reason": "触发路径尚有假设", "evidence": []}
        client = Mock(model_name="offline", complete=Mock(return_value=response(verdict)))
        argv = ["code_review", "--verify-report", str(self._source), "--finding-id", "F0002",
                "--reports-dir", str(self._case / "cli-reports")]
        output = io.StringIO()
        with patch("sys.argv", argv), patch.dict("os.environ", {"DEEPSEEK_API_KEY": "OFFLINE_SECRET"}), \
                patch("code_review.model.DeepSeekReviewer", return_value=client), \
                redirect_stdout(output), redirect_stderr(io.StringIO()):
            self.assertEqual(main(), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["verifications"][0]["finding_id"], "F0002")
        self.assertEqual(result["verification_summary"]["uncertain"], 1)
        self.assertEqual(result["model_attempts"], 1)
        self.assertNotIn("OFFLINE_SECRET", Path(result["report_paths"]["json"]).read_text(encoding="utf-8"))
    # test_cli_selects_one_candidate_and_reports_uncertainty：验证报告入口、候选选择及未决结果展示。
