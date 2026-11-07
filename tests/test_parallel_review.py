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
from code_review.reports import create_report_dir
from contract_fixture import CHANGE_INTENT, create_contract_demo

try:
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
        self.assertEqual(result["prompt_version"], "parallel-discovery-v1")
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
        client = Mock(model_name="offline", complete=Mock(return_value=response()))
        argv = ["code_review", "--repo", str(self._repo), "--base", "plain-base", "--head", "plain-head",
                "--intent", CHANGE_INTENT, "--review-parallel", "--reports-dir", str(self._root / "cli-reports")]
        output = io.StringIO()
        with patch("sys.argv", argv), patch.dict("os.environ", {"DEEPSEEK_API_KEY": "OFFLINE_SECRET"}), \
                patch("code_review.model.DeepSeekReviewer", return_value=client), \
                redirect_stdout(output), redirect_stderr(io.StringIO()):
            self.assertEqual(main(), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(set(result["workers"]), set(WORKER_FOCUS))
        self.assertEqual(result["model_attempts"], 2)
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
