"""用真实 LangGraph 和 Git 样例离线验证并行发现。"""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
from threading import Barrier
import unittest
from unittest.mock import Mock, patch

from code_review.__main__ import main
from code_review.git_input import InputError
from code_review.reports import create_report_dir
from contract_fixture import CHANGE_INTENT, create_contract_demo

try:
    from code_review.evidence_check import PLAN_PROMPT
    from code_review.model import ModelCallError
    from code_review.parallel import WORKER_FOCUS
    from code_review.review_graph import build_review_graph
except ModuleNotFoundError as exc:
    if exc.name not in {"langgraph", "langchain_deepseek"}:
        raise
    build_review_graph = None


CANDIDATE = {
    "title": "未保护的 strlen 调用", "path": "label.cpp", "start_line": 6, "end_line": 6,
    "severity": "high", "origin": "introduced", "trigger": "label_length(false)",
    "impact": "将空指针传给 strlen", "evidence": "    return nullptr;", "suggested_fix": "调用方先判空",
}


def response(*, findings=(), calls=()) -> dict:
    """构造适配器的标准返回值，供离线工作者使用。"""
    return {
        "raw_response": "" if calls else json.dumps({"findings": list(findings)}),
        "finish_reason": "tool_calls" if calls else "stop",
        "model": "offline", "requested_model": "offline", "model_elapsed_seconds": 0.2,
        "usage": {"input_tokens": 20, "output_tokens": 5, "total_tokens": 25},
        "tool_calls": list(calls), "invalid_tool_calls": [],
    }
# response：生成离线测试用的工具请求或最终候选响应。


@unittest.skipIf(build_review_graph is None, "需要项目虚拟环境中的图和模型依赖")
class ParallelReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        """生成可供各项只读测试共用的固定版本仓库。"""
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls._root = Path(temp.name)
        cls._repo = cls._root / "contract"
        create_contract_demo(cls._repo)
    # setUpClass：一次创建固定提交的 Git 样例，各次运行独立保存报告。

    def _run(self, complete, **updates) -> dict:
        """执行并行父图，注入可在本地复现的模型响应。"""
        client = Mock(model_name="offline", complete=Mock(side_effect=complete))
        directory = create_report_dir(self._root / "reports")
        return build_review_graph(client, directory, parallel=True).invoke({
            "repo": str(self._repo), "base": "plain-base", "head": "plain-head", "intent": CHANGE_INTENT, **updates,
        })
    # _run：运行真实并行图并返回完整 State，不使用真实密钥或网络。

    def test_workers_run_concurrently_and_merge_duplicates(self) -> None:
        """两路首轮必须同时进入，分别查阅后才汇总重复候选。"""
        first_requests = Barrier(2, timeout=10)

        def complete(messages, tools):
            """每路先发同 ID 的工具调用，再从各自工具消息检查源码。"""
            system = messages[0]["content"]
            self.assertEqual(sum(focus in system for focus in WORKER_FOCUS.values()), 1)
            self.assertIn("模型调用总预算2次、工具总预算3次", system)
            self.assertTrue(tools)
            if len(messages) == 2:
                first_requests.wait()
                return response(calls=[{"id": "search", "name": "search_code", "args": {"query": "load_label"}}])
            self.assertEqual([message["role"] for message in messages], ["system", "user", "assistant", "tool"])
            self.assertEqual(messages[-1]["tool_call_id"], "search")
            evidence = json.loads(messages[-1]["content"])
            self.assertTrue(any(item["path"] == "caller.cpp" for item in evidence["hits"]))
            return response(findings=[CANDIDATE])
        # complete：用屏障证明真实并发，再验证两路工具历史彼此独立。

        result = self._run(complete)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["prompt_version"], "parallel-discovery-v2")
        self.assertNotIn("evidence_check", result)
        self.assertEqual(result["coverage"], "changed_files_and_retrieved_context")
        self.assertEqual(result["model_attempts"], 4)
        self.assertEqual(result["tool_attempts"], 2)
        self.assertEqual(result["usage"]["total_tokens"], 100)
        self.assertEqual(len(result["findings"]), 1)
        finding = result["findings"][0]
        self.assertEqual(finding["verification_status"], "unverified")
        self.assertEqual(finding["sources"], [
            {"worker": "correctness", "finding_id": "F0001"}, {"worker": "resource_contract", "finding_id": "F0001"},
        ])
        saved = json.loads(Path(result["report_paths"]["json"]).read_text(encoding="utf-8"))
        for worker in saved["workers"].values():
            self.assertEqual(worker["tool_trace"][0]["result"]["commit_sha"], result["head_sha"])
            self.assertTrue(worker["raw_response"])
            self.assertEqual(len(worker["model_history"]), 2)
    # test_workers_run_concurrently_and_merge_duplicates：检查并发、固定版本工具结果、去重及来源记录。

    def test_one_failed_worker_keeps_other_worker_findings(self) -> None:
        """一条分支请求失败时，另一条分支的有效候选仍可见。"""
        def complete(messages, tools):
            """按系统提示词中的分工选择失败分支。"""
            if WORKER_FOCUS["resource_contract"] in messages[0]["content"]:
                raise ModelCallError("模拟模型调用失败")
            return response(findings=[CANDIDATE])
        # complete：模拟资源分支失败和正确性分支正常结束。

        result = self._run(complete)
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["validation_status"], "incomplete")
        self.assertEqual(result["workers"]["resource_contract"]["status"], "failed")
        self.assertEqual(result["errors"], ["resource_contract：模拟模型调用失败"])
        self.assertEqual(len(result["findings"]), 1)
        self.assertEqual(result["model_attempts"], 2)
        self.assertIsNone(result["usage"])
        self.assertNotIn("evidence_check", result)
    # test_one_failed_worker_keeps_other_worker_findings：验证部分失败不会抹掉有效候选或被标记为成功。

    def test_worker_budgets_cap_total_attempts(self) -> None:
        """持续请求工具时两路合计最多 4 次模型请求、6 次工具尝试。"""
        for batch_size, models, executed in ((3, 4, 6), (4, 2, 0)):
            with self.subTest(batch_size=batch_size):
                calls = [
                    {"id": str(index), "name": "read_code", "args": {"path": "caller.cpp"}}
                    for index in range(batch_size)
                ]
                result = self._run(lambda messages, tools: response(calls=calls))
                self.assertEqual(result["status"], "incomplete")
                self.assertEqual(result["model_attempts"], models)
                self.assertEqual(result["tool_attempts"], executed)
                self.assertEqual(len(result["errors"]), 2)
    # test_worker_budgets_cap_total_attempts：验证最大份额和超量工具批次不执行。

    def test_cli_parallel_mode_reports_worker_summaries(self) -> None:
        """命令行显式启用并行模式，输出两路摘要和报告路径。"""
        plan = {"queries": [], "reason": "现有材料足以判断"}
        planned = {**response(), "raw_response": json.dumps(plan)}
        client = Mock(model_name="offline", complete=Mock(side_effect=[response(), response(), planned]))
        argv = ["code_review", "--repo", str(self._repo), "--base", "plain-base", "--head", "plain-head",
                "--intent", CHANGE_INTENT, "--review-parallel", "--reports-dir", str(self._root / "cli-reports")]
        output = io.StringIO()
        with patch("sys.argv", argv), patch.dict("os.environ", {"DEEPSEEK_API_KEY": "OFFLINE_SECRET"}), \
                patch("code_review.model.DeepSeekReviewer", return_value=client), \
                redirect_stdout(output), redirect_stderr(io.StringIO()):
            self.assertEqual(main(), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(set(result["workers"]), set(WORKER_FOCUS))
        self.assertEqual(result["model_attempts"], 3)
        self.assertEqual(result["evidence_check"]["plan"], plan)
        self.assertEqual(result["evidence_check"]["model_attempts"], 1)
        self.assertEqual(result["tool_attempts"], 0)
        self.assertEqual(result["coverage"], "changed_files_only")
        self.assertTrue(Path(result["report_paths"]["markdown"]).exists())
    # test_cli_parallel_mode_reports_worker_summaries：验证新入口、退出码和轻量终端摘要。

    def test_no_changes_skips_both_workers(self) -> None:
        """空差异直接保存报告，两路均不发起请求。"""
        complete = Mock(side_effect=AssertionError("无差异时不可调用模型"))
        result = self._run(complete, head="plain-base")
        self.assertEqual(result["status"], "no_changes")
        self.assertEqual(result.get("workers", {}), {})
        self.assertEqual(result["model_attempts"], 0)
        complete.assert_not_called()
    # test_no_changes_skips_both_workers：验证父图在无差异时不会启动工作者。

    def test_empty_workers_get_caller_evidence_on_both_samples(self) -> None:
        """两路漏查时补查固定 head，再用调用点区分有无保护。"""
        plan = {"queries": ["load_label"], "reason": "需要核对调用方如何处理返回值"}

        def complete(messages, tools=None):
            """先模拟两路空候选，补查阶段只依据收到的源码选择候选。"""
            if tools:
                return response()
            if messages[0]["content"].startswith(PLAN_PROMPT):
                return {**response(), "raw_response": json.dumps(plan)}
            material = json.loads(messages[1]["content"])
            search = material["search_results"][0]["result"]
            self.assertEqual(search["commit_sha"], material["head_sha"])
            caller = [line["text"] for hit in search["hits"] if hit["path"] == "caller.cpp" for line in hit["lines"]]
            self.assertTrue(any("std::strlen(" in line for line in caller))
            protected = any("if (label == nullptr)" in line for line in caller)
            return response(findings=[] if protected else [CANDIDATE])
        # complete：检查实际 Git 查询证据，再返回用于验证流程的人工候选。

        for group, count in (("plain", 1), ("guarded", 0)):
            with self.subTest(group=group):
                result = self._run(complete, base=f"{group}-base", head=f"{group}-head")
                self.assertEqual(result["status"], "completed")
                self.assertEqual(result["model_attempts"], 4)
                self.assertEqual(result["tool_attempts"], 1)
                self.assertEqual(result["usage"]["total_tokens"], 100)
                self.assertEqual(result["coverage"], "changed_files_and_retrieved_context")
                self.assertEqual(len(result["findings"]), count)
                self.assertTrue(all(worker["findings"] == [] for worker in result["workers"].values()))
                if count:
                    self.assertEqual(result["findings"][0]["sources"], [
                        {"worker": "evidence_check", "finding_id": "F0001"},
                    ])
                    self.assertEqual(result["findings"][0]["verification_status"], "unverified")
                saved = json.loads(Path(result["report_paths"]["json"]).read_text(encoding="utf-8"))
                self.assertEqual(saved["evidence_check"]["plan"], plan)
                self.assertEqual([entry["phase"] for entry in saved["evidence_check"]["model_history"]], ["plan", "review"])
    # test_empty_workers_get_caller_evidence_on_both_samples：覆盖条件路由、查询、候选汇总和报告留痕。

    def test_literal_evidence_queries_reach_frozen_repository(self) -> None:
        """重放服务器计划，签名片段与普通函数名均原样搜索固定 head。"""
        plan = {"queries": ["load_label", "label_length", "load_label(bool"], "reason": "核对实现和调用方"}

        def complete(messages, tools=None):
            """两路返回空候选后，检查计划中的全部搜索和真实调用方代码。"""
            if tools:
                return response()
            if messages[0]["content"].startswith(PLAN_PROMPT):
                return {**response(), "raw_response": json.dumps(plan)}
            material = json.loads(messages[1]["content"])
            searches = material["search_results"]
            self.assertEqual([call["args"]["query"] for call in searches], plan["queries"])
            for call in searches:
                self.assertEqual(call["args"]["version"], "head")
                self.assertEqual(call["result"]["commit_sha"], material["head_sha"])
                self.assertTrue(call["result"]["hits"])
            caller = [line["text"] for hit in searches[0]["result"]["hits"]
                      if hit["path"] == "caller.cpp" for line in hit["lines"]]
            protected = any("if (label == nullptr)" in line for line in caller)
            return response(findings=[] if protected else [CANDIDATE])
        # complete：依据真实搜索片段区分保护路径，并验证签名查询没有被改写。

        for group, count in (("plain", 1), ("guarded", 0)):
            with self.subTest(group=group):
                result = self._run(complete, base=f"{group}-base", head=f"{group}-head")
                self.assertEqual(result["status"], "completed")
                self.assertEqual(result["model_attempts"], 4)
                self.assertEqual(result["tool_attempts"], 3)
                self.assertEqual(len(result["findings"]), count)
                saved = json.loads(Path(result["report_paths"]["json"]).read_text(encoding="utf-8"))
                self.assertEqual(saved["evidence_check"]["plan"], plan)
                self.assertEqual(len(saved["evidence_check"]["tool_trace"]), 3)
    # test_literal_evidence_queries_reach_frozen_repository：回归服务器签名查询故障，检查真实 Git 取证和报告。

    def test_invalid_evidence_plan_stops_without_search(self) -> None:
        """超量、重复、非法查询字符串或缺理由时整批拒绝。"""
        invalid_plans = (
            (["a", "b", "c", "d"], "太多"), (["a", "a"], "重复"), ("load_label", "非列表"),
            ([""], "空查询"), ([" "], "纯空白"), (["a" * 161], "超长"), ([7], "非字符串"),
            (["a\nb"], "换行"), (["a\rb"], "回车"), (["a\0b"], "空字符"), ([], ""),
        )
        for queries, reason in invalid_plans:
            with self.subTest(queries=queries, reason=reason):
                planned = {**response(), "raw_response": json.dumps({"queries": queries, "reason": reason})}
                complete = Mock(side_effect=[response(), response(), planned])
                result = self._run(complete)
                self.assertEqual(result["status"], "incomplete")
                self.assertEqual(result["model_attempts"], 3)
                self.assertEqual(result["tool_attempts"], 0)
                self.assertIsNone(result["evidence_check"]["plan"])
                self.assertTrue(result["errors"][0].startswith("evidence_check："))
    # test_invalid_evidence_plan_stops_without_search：非法计划会留下错误记录，避免额外工具和模型调用。

    def test_evidence_search_failure_keeps_gap_without_final_request(self) -> None:
        """所有查询失败时保留错误轨迹，停止最终判断。"""
        planned = {**response(), "raw_response": json.dumps({"queries": ["load_label"], "reason": "核对调用"})}
        complete = Mock(side_effect=[response(), response(), planned])
        with patch("code_review.repository.RepositoryReader.search_code", side_effect=InputError("模拟 Git 读取失败")):
            result = self._run(complete)
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["model_attempts"], 3)
        self.assertEqual(result["tool_attempts"], 1)
        self.assertEqual(result["coverage"], "changed_files_only")
        self.assertEqual(result["evidence_check"]["tool_trace"][0]["result"], {"error": "模拟 Git 读取失败"})
        self.assertTrue(result["context_gaps"])
    # test_evidence_search_failure_keeps_gap_without_final_request：确认失败的查询不会伪装成新增源码证据。

    def test_existing_candidate_bypasses_evidence_check(self) -> None:
        """即使未查阅，两路已产生候选时直接汇总。"""
        result = self._run(lambda messages, tools: response(findings=[CANDIDATE]))
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["model_attempts"], 2)
        self.assertEqual(len(result["findings"]), 1)
        self.assertNotIn("evidence_check", result)
    # test_existing_candidate_bypasses_evidence_check：仅对双路零候选启用补查。
