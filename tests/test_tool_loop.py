"""真实适配器、Git和图配合模拟HTTP，离线验证工具循环与共享预算。"""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from code_review.prompts import MAX_PROMPT_BYTES
from code_review.__main__ import main
from code_review.reports import create_report_dir
from contract_fixture import CHANGE_INTENT, create_contract_demo
from demo_fixture import create_cross_file_demo

try:
    import httpx
    from code_review.model import DeepSeekReviewer
    from code_review.review_graph import build_review_graph
except ModuleNotFoundError as exc:
    if exc.name not in {"httpx", "langgraph", "langchain_deepseek"}:
        raise
    build_review_graph = None


def tool_call(name: str, args: dict, call_id: str = "call-1") -> dict:
    """构造服务端工具请求，供离线传输返回。"""
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
# tool_call：人工构造HTTP工具调用格式，不代表模型实际选择。


@unittest.skipIf(build_review_graph is None, "需要项目虚拟环境中的图和模型依赖")
class ToolLoopTests(unittest.TestCase):
    def setUp(self) -> None:
        """创建独立跨文件仓库和模拟HTTP响应队列。"""
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self._root = Path(self._temp.name)
        self._repo = self._root / "cross-file"
        create_cross_file_demo(self._repo)
        self._requests = []
        self._responses = []
        self._http = httpx.Client(transport=httpx.MockTransport(self._respond))
        self.addCleanup(self._http.close)
        self._client = DeepSeekReviewer("OFFLINE_SECRET", http_client=self._http)
    # setUp：准备真实跨文件证据和离线模型传输，不访问外网。

    def _respond(self, request):
        """逐次返回预设的助手消息与结束原因，记录真实请求体。"""
        self._requests.append(json.loads(request.content))
        message, finish = self._responses.pop(0)
        return httpx.Response(200, json={
            "id": "chatcmpl-offline", "object": "chat.completion", "model": "deepseek-flash",
            "choices": [{"index": 0, "message": {"role": "assistant", **message}, "finish_reason": finish}],
            "usage": {"prompt_tokens": 200, "completion_tokens": 50, "total_tokens": 250},
        })
    # _respond：用人工响应驱动真实适配器，统计每轮实际发出的请求。

    def _run(self, **updates) -> dict:
        """执行带工具的审查图并返回最终状态。"""
        directory = create_report_dir(self._root / "reports")
        return build_review_graph(self._client, directory, with_tools=True).invoke({
            "repo": str(self._repo), "base": "context-base", "head": "context-head",
            "intent": "检查边界变更及调用方", **updates,
        })
    # _run：在唯一报告目录中运行有预算的工具图。

    def test_search_read_and_final_response(self) -> None:
        """先搜索未修改调用方，再展开读取，最终JSON正确定位变更文件。"""
        candidate = {
            "title": "相等边界越界", "path": "read_value.cpp", "start_line": 6, "end_line": 9,
            "severity": "high", "origin": "introduced", "trigger": "caller.cpp调用时values为空",
            "impact": "index=0会越界", "evidence": "out = values[index];", "suggested_fix": "恢复>=",
        }
        self._responses = [
            ({"content": "", "tool_calls": [tool_call("search_code", {"query": "read_value"}, "search")]}, "tool_calls"),
            ({"content": "", "tool_calls": [tool_call("read_code", {"path": "caller.cpp"}, "read")]}, "tool_calls"),
            ({"content": json.dumps({"findings": [candidate]})}, "stop"),
        ]
        result = self._run()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["model_attempts"], 3)
        self.assertEqual(result["tool_attempts"], 2)
        self.assertEqual(result["usage"]["total_tokens"], 750)
        self.assertEqual(result["prompt_version"], "repository-review-v3")
        system_message, user_message = self._requests[0]["messages"]
        self.assertEqual(system_message["role"], "system")
        self.assertIn("包括零候选", system_message["content"])
        self.assertIn("返回值的可空性", system_message["content"])
        self.assertEqual(json.loads(user_message["content"])["intent"], "检查边界变更及调用方")
        search = result["tool_trace"][0]["result"]
        self.assertTrue(any(hit["path"] == "caller.cpp" for hit in search["hits"]))
        self.assertEqual(result["tool_trace"][1]["result"]["commit_sha"], result["head_sha"])
        tools = [message for message in self._requests[-1]["messages"] if message["role"] == "tool"]
        self.assertEqual([message["tool_call_id"] for message in tools], ["search", "read"])
        saved = Path(result["report_paths"]["json"]).read_text(encoding="utf-8")
        self.assertIn("caller.cpp", saved)
        self.assertNotIn("OFFLINE_SECRET", saved)
        self.assertEqual(json.loads(saved)["tool_schemas"], self._requests[0]["tools"])
        self.assertEqual(result["findings"][0]["verification_status"], "unverified")
    # test_search_read_and_final_response：验证跨文件查阅、调用ID、用量累加及最终证据保留。

    def test_model_can_finish_without_tools(self) -> None:
        """模型不需要补查时可直接结束，不伪称已经搜索仓库。"""
        self._responses = [({"content": '{"findings":[]}'}, "stop")]
        result = self._run()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["tool_attempts"], 0)
        self.assertEqual(result["coverage"], "changed_files_only")
        self.assertNotIn("tool_choice", self._requests[0])
    # test_model_can_finish_without_tools：验证工具可按需调用而非强制搜索和展开。

    def test_added_null_return_requires_first_head_search(self) -> None:
        """成对样例均须首轮搜索，搜完可使用片段直接完成审查。"""
        repo = self._root / "contract"
        create_contract_demo(repo)
        for group in ("plain", "guarded"):
            with self.subTest(group=group):
                self._requests.clear()
                self._responses = [
                    ({"content": "", "tool_calls": [tool_call("search_code", {"query": "load_label"})]}, "tool_calls"),
                    ({"content": '{"findings":[]}'}, "stop"),
                ]
                result = self._run(repo=str(repo), base=f"{group}-base", head=f"{group}-head", intent=CHANGE_INTENT)
                self.assertEqual(result["status"], "completed")
                self.assertEqual(result["tool_attempts"], 1)
                self.assertEqual(self._requests[0]["tool_choice"], {
                    "type": "function", "function": {"name": "search_code"},
                })
                self.assertNotIn("tool_choice", self._requests[1])
                self.assertEqual(result["model_history"][0]["tool_choice"], "search_code")
                snippets = json.loads(self._requests[1]["messages"][-1]["content"])
                self.assertEqual(snippets["commit_sha"], result["head_sha"])
                caller = [line["text"] for hit in snippets["hits"] if hit["path"] == "caller.cpp" for line in hit["lines"]]
                self.assertEqual(any("if (label == nullptr)" in line for line in caller), group == "guarded")
                self.assertTrue(any("std::strlen(" in line for line in caller))
    # test_added_null_return_requires_first_head_search：验证两组都执行首轮 head 搜索并把调用点交给后续请求。

    def test_missing_required_head_search_is_incomplete(self) -> None:
        """直接返回零候选或只请求搜索 base 都无法完成本轮。"""
        repo = self._root / "contract"
        create_contract_demo(repo)
        responses = [
            ({"content": '{"findings":[]}'}, "stop"),
            ({"content": "", "tool_calls": [tool_call("search_code", {"query": "load_label", "version": "base"})]}, "tool_calls"),
        ]
        for response in responses:
            with self.subTest(finish_reason=response[1]):
                self._responses = [response]
                result = self._run(repo=str(repo), base="guarded-base", head="guarded-head", intent=CHANGE_INTENT)
                self.assertEqual(result["status"], "incomplete")
                self.assertEqual(result["model_attempts"], 1)
                self.assertEqual(result["tool_attempts"], 0)
                self.assertEqual(result["validation_status"], "not_run")
                self.assertTrue(result["context_gaps"])
    # test_missing_required_head_search_is_incomplete：验证缺少必需搜索时保留上下文缺口并停止。

    def test_model_budget_stops_before_fifth_call(self) -> None:
        """模型一直要求查阅时，第四次请求后停止且不执行悬挂调用。"""
        self._responses = [({"content": "", "tool_calls": [tool_call("read_code", {"path": "caller.cpp"}, f"read-{index}")]}, "tool_calls") for index in range(4)]
        result = self._run()
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(len(self._requests), 4)
        self.assertEqual(result["tool_attempts"], 3)
        self.assertTrue(result["errors"])
    # test_model_budget_stops_before_fifth_call：验证模型预算限制整个循环。

    def test_tool_batch_exceeding_remaining_budget_is_not_executed(self) -> None:
        """一个批次请求过多工具时整批停止，不留部分配对后继续调用。"""
        calls = [tool_call("read_code", {"path": "caller.cpp"}, str(index)) for index in range(7)]
        self._responses = [({"content": "", "tool_calls": calls}, "tool_calls")]
        result = self._run()
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["tool_attempts"], 0)
        self.assertEqual(len(self._requests), 1)
    # test_tool_batch_exceeding_remaining_budget_is_not_executed：验证整批工具请求不突破共享预算。

    def test_unknown_tool_is_reported_and_does_not_hide_gap(self) -> None:
        """未知工具以原ID回传错误，最终零候选仍不能掩盖覆盖不足。"""
        self._responses = [
            ({"content": "", "tool_calls": [tool_call("run_shell", {}, "bad")]}, "tool_calls"),
            ({"content": '{"findings":[]}'}, "stop"),
        ]
        result = self._run()
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(self._requests[1]["messages"][-1]["tool_call_id"], "bad")
        self.assertIn("error", json.loads(self._requests[1]["messages"][-1]["content"]))
        self.assertTrue(result["context_gaps"])
    # test_unknown_tool_is_reported_and_does_not_hide_gap：验证只读工具白名单和覆盖缺口报告。

    def test_truncated_search_is_visible_in_final_status(self) -> None:
        """搜索被截断后，即使最终JSON合格仍保留不完整状态。"""
        self._responses = [
            ({"content": "", "tool_calls": [tool_call("search_code", {"query": "read_value", "max_hits": 1})]}, "tool_calls"),
            ({"content": '{"findings":[]}'}, "stop"),
        ]
        result = self._run()
        self.assertEqual(result["validation_status"], "validated")
        self.assertEqual(result["status"], "incomplete")
        self.assertTrue(result["context_gaps"])
    # test_truncated_search_is_visible_in_final_status：区分候选格式通过和检索覆盖完整。

    def test_history_budget_stops_next_request(self) -> None:
        """助手正文和工具结果也计入后续请求预算。"""
        self._responses = [({"content": "x" * MAX_PROMPT_BYTES, "tool_calls": [tool_call("read_code", {"path": "caller.cpp"})]}, "tool_calls")]
        result = self._run()
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(len(self._requests), 1)
        self.assertIn("48 KiB", result["errors"][0])
    # test_history_budget_stops_next_request：验证多轮历史不能绕过输入预算。

    def test_invalid_arguments_are_not_executed(self) -> None:
        """服务返回不可解析工具参数时直接失败并保留该轮响应。"""
        call = tool_call("read_code", {})
        call["function"]["arguments"] = "{"
        self._responses = [({"content": "", "tool_calls": [call]}, "tool_calls")]
        result = self._run()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["tool_attempts"], 0)
        self.assertTrue(result["model_history"][0]["invalid_tool_calls"])
    # test_invalid_arguments_are_not_executed：验证不解析成功的工具调用不会被执行。

    def test_no_changes_makes_no_request(self) -> None:
        """工具模式下空差异仍不调用模型。"""
        result = self._run(head="context-base")
        self.assertEqual(result["status"], "no_changes")
        self.assertEqual(self._requests, [])
    # test_no_changes_makes_no_request：验证原有空差异路径在工具模式下继续成立。

    def test_cli_explicit_tool_mode(self) -> None:
        """命令行显式入口传入工具模式并输出计数和覆盖信息。"""
        self._responses = [({"content": '{"findings":[]}'}, "stop")]
        argv = ["code_review", "--repo", str(self._repo), "--base", "context-base", "--head", "context-head",
                "--intent", "检查调用方", "--review-tools", "--reports-dir", str(self._root / "cli-reports")]
        output = io.StringIO()
        with patch("sys.argv", argv), patch.dict("os.environ", {"DEEPSEEK_API_KEY": "OFFLINE_SECRET"}), \
                patch("code_review.model.DeepSeekReviewer", return_value=self._client), \
                redirect_stdout(output), redirect_stderr(io.StringIO()):
            code = main()
        result = json.loads(output.getvalue())
        self.assertEqual(code, 0)
        self.assertEqual(result["model_attempts"], 1)
        self.assertEqual(result["tool_attempts"], 0)
        self.assertTrue(self._requests[0]["tools"])
    # test_cli_explicit_tool_mode：验证 --review-tools 确实绑定工具而旧 --review 不受影响。


if __name__ == "__main__":
    unittest.main()
