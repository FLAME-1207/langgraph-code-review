"""使用模拟 HTTP 响应测试真实图、LangChain 适配和报告，无外部请求。"""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from code_review.context import collect_context
from code_review.__main__ import main
from code_review.git_input import InputError, prepare_review
from code_review.prompts import MAX_PROMPT_BYTES, build_messages
from code_review.reports import create_report_dir, write_reports
from demo_fixture import create_demo

try:
    import httpx
    from code_review.model import DeepSeekReviewer
    from code_review.review_graph import build_review_graph
except ModuleNotFoundError as exc:
    if exc.name not in {"langgraph", "langchain_deepseek", "httpx"}:
        raise
    build_review_graph = None


@unittest.skipIf(build_review_graph is None, "请先安装项目 requirements.txt 再运行单路审查集成测试")
class LiveReviewTests(unittest.TestCase):
    def setUp(self) -> None:
        """建立真实 Git 仓库、离线 HTTP 传输及临时报告根目录。"""
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self._root = Path(self._temp.name)
        self._repo = self._root / "demo"
        create_demo(self._repo)
        self._requests = []
        self._http_status = 200
        self._finish = "stop"
        self._text = json.dumps({"findings": [{
            "title": "边界检查遗漏相等情况", "path": "read_value.cpp", "start_line": 6, "end_line": 6,
            "severity": "high", "origin": "introduced", "trigger": "index 等于 size",
            "impact": "越界访问", "evidence": "if (index > values.size()) {", "suggested_fix": "恢复 >=",
        }]}, ensure_ascii=False)
        self._transport_client = httpx.Client(transport=httpx.MockTransport(self._respond))
        self.addCleanup(self._transport_client.close)
        self._reviewer = DeepSeekReviewer("OFFLINE_TEST_SECRET", http_client=self._transport_client)
        self._request = {"repo": str(self._repo), "base": "base", "head": "buggy", "intent": "检查边界"}
    # setUp：准备独立样例、人工 HTTP 响应和真实适配器，禁止真实外网调用。

    def _respond(self, request):
        """捕获请求体并返回人工构造的 Chat Completions 响应。"""
        self._requests.append(json.loads(request.content))
        if self._http_status != 200:
            return httpx.Response(self._http_status, json={"error": {"message": "offline failure", "type": "server_error"}})
        return httpx.Response(200, json={
            "id": "chatcmpl-offline", "object": "chat.completion", "model": "deepseek-flash",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": self._text}, "finish_reason": self._finish}],
            "usage": {"prompt_tokens": 200, "completion_tokens": 50, "total_tokens": 250},
        })
    # _respond：用离线 HTTP 响应覆盖线上成功或失败路径，并统计实际发送次数。

    def _run(self, **request_updates) -> dict:
        """创建新报告目录并执行真实审查图。"""
        self._directory = create_report_dir(self._root / "reports")
        graph = build_review_graph(self._reviewer, self._directory)
        return graph.invoke({**self._request, **request_updates})
    # _run：每次使用独立目录运行图，避免覆盖其他测试结果。

    def test_success_report_and_prompt(self) -> None:
        """验证单次请求、完整提示词、校验和报告，同时确保密钥不进记录。"""
        result = self._run()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(self._requests), 1)
        payload = self._requests[0]
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertEqual(payload["thinking"], {"type": "disabled"})
        material = json.loads(payload["messages"][1]["content"])
        self.assertEqual(material["review_rules"]["commit_sha"], result["head_sha"])
        self.assertEqual(material["files"][0]["head_lines"][5]["line"], 6)
        self.assertEqual(result["findings"][0]["verification_status"], "unverified")
        self.assertEqual(result["usage"]["total_tokens"], 250)
        saved_text = Path(result["report_paths"]["json"]).read_text(encoding="utf-8")
        self.assertNotIn("OFFLINE_TEST_SECRET", saved_text)
        saved = json.loads(saved_text)
        self.assertEqual(saved["raw_response"], self._text)
        self.assertEqual(saved["model_messages"], payload["messages"])
        self.assertTrue(Path(result["report_paths"]["markdown"]).exists())
    # test_success_report_and_prompt：验证真实适配器到图和报告的完整离线路径。

    def test_empty_candidates_are_successful_but_not_approval(self) -> None:
        """正常返回零候选时仍保留请求记录，不表示代码无缺陷。"""
        self._text = '{"findings":[]}'
        result = self._run()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["findings"], [])
        text = Path(result["report_paths"]["markdown"]).read_text(encoding="utf-8")
        self.assertIn("不保证代码没有缺陷", text)
    # test_empty_candidates_are_successful_but_not_approval：区分成功零候选与合并批准。

    def test_invalid_outputs_are_preserved(self) -> None:
        """非法 JSON、空白正文及错误行号都保存原始响应，不伪装成功。"""
        candidate = json.loads(self._text)["findings"][0]
        cases = [("not json", "failed"), ("   ", "failed"),
                 (json.dumps({"findings": [{**candidate, "start_line": 999, "end_line": 999}]}), "incomplete")]
        for text, status in cases:
            with self.subTest(status=status, text=text):
                self._text = text
                result = self._run()
                self.assertEqual(result["status"], status)
                self.assertEqual(result["raw_response"], text)
                self.assertTrue(result["validation_errors"])
    # test_invalid_outputs_are_preserved：验证输出失败和部分失败均可追溯。

    def test_truncation_is_failure_even_with_parseable_json(self) -> None:
        """即便正文碰巧是合法 JSON，长度截断也不能被当成完整成功。"""
        self._finish = "length"
        result = self._run()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["raw_response"], self._text)
        self.assertTrue(result["errors"])
    # test_truncation_is_failure_even_with_parseable_json：验证结束原因优先于格式通过结果。

    def test_http_failure_has_no_retry(self) -> None:
        """服务失败只发送一次请求，生成失败报告且不记录凭据。"""
        self._http_status = 500
        result = self._run()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(self._requests), 1)
        self.assertIsNone(result["candidate_findings"])
        self.assertNotIn("OFFLINE_TEST_SECRET", json.dumps(result))
    # test_http_failure_has_no_retry：验证关闭自动重试，并区分请求失败和零候选。

    def test_no_changes_never_calls_model(self) -> None:
        """空差异绕过收集和模型，直接保存无差异记录。"""
        result = self._run(head="base")
        self.assertEqual(result["status"], "no_changes")
        self.assertEqual(self._requests, [])
        self.assertEqual(result["validation_status"], "not_run")
        self.assertTrue(Path(result["report_paths"]["json"]).exists())
    # test_no_changes_never_calls_model：验证空差异不会增加模型费用。

    def test_prompt_budget_fails_before_request(self) -> None:
        """完整提示词超限时，在发送请求前生成失败记录。"""
        result = self._run(intent="x" * MAX_PROMPT_BYTES)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(self._requests, [])
        self.assertIn("48 KiB", result["errors"][0])
    # test_prompt_budget_fails_before_request：验证输入预算阻止超限请求。

    def test_rules_must_match_head(self) -> None:
        """规则版本不一致时，提示词构造明确失败。"""
        context = collect_context(prepare_review(self._repo, "base", "buggy", "检查"))
        context["review_rules"]["commit_sha"] = context["base_sha"]
        with self.assertRaises(InputError):
            build_messages(context)
        self.assertEqual(self._requests, [])
    # test_rules_must_match_head：验证模型材料继续遵守用户指定的 head 规则策略。

    def test_report_refuses_overwrite(self) -> None:
        """再次写入同一运行目录时拒绝覆盖原始证据。"""
        result = self._run()
        path = Path(result["report_paths"]["json"])
        previous = path.read_bytes()
        with self.assertRaises(FileExistsError):
            write_reports(result, self._directory)
        self.assertEqual(path.read_bytes(), previous)
    # test_report_refuses_overwrite：验证已保存记录不会被后续写入悄悄覆盖。

    def test_cli_reports_success_and_failure_exit_codes(self) -> None:
        """命令行成功返回零，服务失败返回三，且标准输出保留可解析摘要。"""
        argv = ["code_review", "--repo", str(self._repo), "--base", "base", "--head", "buggy",
                "--intent", "检查边界", "--review", "--reports-dir", str(self._root / "cli-reports")]
        for http_status, expected_code in ((200, 0), (500, 3)):
            self._http_status = http_status
            output = io.StringIO()
            with patch("sys.argv", argv), patch.dict("os.environ", {"DEEPSEEK_API_KEY": "OFFLINE_TEST_SECRET"}), \
                    patch("code_review.model.DeepSeekReviewer", return_value=self._reviewer), \
                    redirect_stdout(output), redirect_stderr(io.StringIO()):
                code = main()
            self.assertEqual(code, expected_code)
            summary = json.loads(output.getvalue())
            self.assertEqual(summary["model_attempts"], 1)
            self.assertTrue(Path(summary["report_paths"]["json"]).exists())
    # test_cli_reports_success_and_failure_exit_codes：验证真实命令行分支的退出码与报告摘要。


if __name__ == "__main__":
    unittest.main()
