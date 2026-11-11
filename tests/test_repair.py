"""使用真实 Git、人工检查点和离线模型验证受控修复。"""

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
from test_human_review import start_human_review
from test_parallel_review import CANDIDATE, build_review_graph, response
from test_review_pipeline import LABEL_EVIDENCE, vote_response

if build_review_graph is not None and start_human_review is not None:
    from code_review.incremental import PROMPT as INCREMENTAL_PROMPT


OLD_LINE = "    return std::strlen(load_label(custom));"
NEW_LINES = ("    const char* label = load_label(custom);\n"
             "    if (label == nullptr) {\n"
             "        return 0;\n"
             "    }\n"
             "    return std::strlen(label);")
EDIT = {"old_text": OLD_LINE, "new_text": NEW_LINES, "reason": "空标签在调用 strlen 前返回"}


@unittest.skipIf(build_review_graph is None or start_human_review is None, "需要图、SQLite 和模型依赖")
class RepairTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self._root = Path(temporary.name)
        self._repo = self._root / "contract"
        create_contract_demo(self._repo)

        def complete(messages, tools=None):
            if "本工作者的审查侧重点" in messages[0]["content"]:
                return response(findings=[CANDIDATE])
            return vote_response("confirmed", [LABEL_EVIDENCE])
        # complete：在普通评审中确认一个实际可定位的候选。

        code, result = self._invoke(complete, "--repo", str(self._repo), "--base", "plain-base",
                                    "--head", "plain-head", "--intent", CHANGE_INTENT,
                                    "--review-pipeline", "--human-review", "--non-interactive")
        self.assertEqual(code, 3)
        self._human = result["human_review"]
        self._report = Path(result["report_paths"]["json"])
    # setUp：创建真实 Git 和需要人工决定的初始主图记录。

    def _invoke(self, complete, *args: str) -> tuple[int, dict]:
        output = io.StringIO()
        client = Mock(model_name="offline", complete=Mock(side_effect=complete))
        argv = ["code_review", "--reports-dir", str(self._root / "reports"), *args]
        with patch("sys.argv", argv), redirect_stdout(output), redirect_stderr(io.StringIO()), \
                patch.dict("os.environ", {"DEEPSEEK_API_KEY": "offline"}), \
                patch("code_review.model.DeepSeekReviewer", return_value=client):
            code = main()
        return code, json.loads(output.getvalue()) if output.getvalue() else {}
    # _invoke：调用真实 CLI 并用离线模型响应验证调用边界。

    def _decide(self, action: str) -> None:
        path = self._root / "decision.json"
        path.write_text(json.dumps({
            "review_id": self._human["review_id"], "head_sha": self._human["head_sha"], "reviewer": "reviewer",
            "decisions": [{"finding_id": "F0001", "action": action, "reason": "离线验证"}],
        }), encoding="utf-8")
        code, _ = self._invoke(None, "--resume-human-review", str(self._report.parent), "--decisions", str(path))
        self.assertEqual(code, 0 if action == "reject" else 3)
    # _decide：将指定的人工作业决定写入真实 SQLite 检查点。

    def _repair(self, complete, target: str = "caller.cpp") -> tuple[int, dict]:
        return self._invoke(complete, "--repair-report", str(self._report), "--finding-id", "F0001", "--repair-file", target)
    # _repair：选择旧候选和未修改过的调用方作为修复目标。

    def test_patch_applies_and_new_commit_can_be_re_reviewed(self) -> None:
        self._decide("request_fix")
        dirty = b"// Dirty worktree, different from the reviewed head.\n"
        (self._repo / "caller.cpp").write_bytes(dirty)

        def propose(messages, **kwargs):
            self.assertEqual(kwargs, {})
            material = json.loads(messages[1]["content"])
            self.assertIn(OLD_LINE, material["target_content"])
            self.assertIn("return nullptr;", material["candidate_file_content"])
            return {**response(), "raw_response": json.dumps(EDIT)}
        # propose：模拟模型只在固定提交的调用方中生成判空修复。

        code, result = self._repair(propose)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["status"], "patch_ready")
        self.assertEqual(result["model_attempts"], 1)
        self.assertEqual((self._repo / "caller.cpp").read_bytes(), dirty)
        patch_path = Path(result["report_paths"]["patch"])
        self.assertTrue(patch_path.is_file())
        worktree = self._root / "fixed"
        subprocess.run(["git", "-C", str(self._repo), "worktree", "add", "--detach", str(worktree),
                        self._human["head_sha"]], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(worktree), "apply", str(patch_path)], check=True, capture_output=True)
        self.assertIn(NEW_LINES, (worktree / "caller.cpp").read_text(encoding="utf-8"))
        subprocess.run(["git", "-C", str(worktree), "-c", "user.name=Repair Test",
                        "-c", "user.email=repair@example.invalid", "-c", "commit.gpgsign=false",
                        "commit", "-am", "Check the label before taking its length"], check=True, capture_output=True)
        new_head = subprocess.check_output(["git", "-C", str(worktree), "rev-parse", "HEAD"], text=True).strip()
        if shutil.which("g++"):
            check_code, checks = self._invoke(None, "--repo", str(worktree), "--head", new_head, "--run-checks", "contract")
            self.assertEqual(check_code, 0, checks)
            self.assertEqual(checks["checks"]["tests"], "passed")

        def verify(messages, tools=None):
            if messages[0]["content"].startswith(INCREMENTAL_PROMPT):
                return vote_response("rejected", [
                    {"version": "head", "path": "caller.cpp", "start_line": 8, "end_line": 9,
                     "quote": "    if (label == nullptr) {\n        return 0;"},
                ], reason="新调用方已判空")
            if tools:
                return response()
            return {**response(), "raw_response": '{"queries":[],"reason":"离线验证"}'}
        # verify：在新提交上引用真实的源码反证，关闭旧候选。

        code, followup = self._invoke(verify, "--review-pipeline", "--re-review", str(self._report),
                                      "--head", new_head, "--intent", "在读取标签长度前检查空值")
        self.assertEqual(code, 0)
        self.assertEqual(followup["incremental_review"]["issues"][0]["outcome"], "resolved")
    # test_patch_applies_and_new_commit_can_be_re_reviewed：验证隔离生成、外部应用、新提交和复审闭环。

    def test_invalid_model_edit_leaves_an_audit_without_patch(self) -> None:
        self._decide("confirm")
        for invalid in ({**EDIT, "old_text": "missing"}, {**EDIT, "new_text": OLD_LINE}, {**EDIT, "path": "other.cpp"}):
            with self.subTest(invalid=invalid):
                code, result = self._repair(Mock(return_value={**response(), "raw_response": json.dumps(invalid)}))
                self.assertEqual(code, 3)
                self.assertEqual(result["status"], "failed")
                self.assertNotIn("patch", result["report_paths"])
                self.assertTrue(Path(result["report_paths"]["json"]).is_file())
    # test_invalid_model_edit_leaves_an_audit_without_patch：拒绝缺失原文、空改动和额外字段。

    def test_pending_rejected_and_invalid_targets_do_not_call_model(self) -> None:
        unexpected = Mock(side_effect=AssertionError("无有效授权不应请求模型"))
        self.assertEqual(self._repair(unexpected)[0], 2)
        self._decide("reject")
        self.assertEqual(self._repair(unexpected)[0], 2)
        self.assertEqual(self._repair(unexpected, "../caller.cpp")[0], 2)
        unexpected.assert_not_called()
    # test_pending_rejected_and_invalid_targets_do_not_call_model：未决、已驳回或越界路径在模型前失败。

    def test_terminal_can_pause_and_then_generate_a_patch(self) -> None:
        unexpected = Mock(side_effect=AssertionError("暂停不应调用模型"))
        args = ("--resume-human-review", str(self._report.parent), "--interactive")
        with patch("sys.stdin", io.StringIO("\n")) as terminal, patch.object(terminal, "isatty", return_value=True):
            code, paused = self._invoke(unexpected, *args)
        self.assertEqual(code, 3)
        self.assertEqual(paused["status"], "awaiting_human")
        unexpected.assert_not_called()

        propose = Mock(return_value={**response(), "raw_response": json.dumps(EDIT)})
        with patch("sys.stdin", io.StringIO("y\nreviewer\ncaller.cpp\n")) as terminal, \
                patch.object(terminal, "isatty", return_value=True):
            code, resumed = self._invoke(propose, *args)
        self.assertEqual(code, 3)
        self.assertEqual(resumed["status"], "completed")
        self.assertEqual(resumed["decision"]["decisions"][0]["action"], "request_fix")
        self.assertEqual(resumed["repair"]["status"], "patch_ready")
        self.assertEqual(self._invoke(None, "--resume-human-review", str(self._report.parent))[1]["decision"],
                         resumed["decision"])
        propose.assert_called_once()
    # test_terminal_can_pause_and_then_generate_a_patch：验证终端回车暂停，确认后持久化并生成补丁。

    def test_initial_pipeline_prompts_only_in_an_interactive_terminal(self) -> None:
        def complete(messages, tools=None):
            if "本工作者的审查侧重点" in messages[0]["content"]:
                return response(findings=[CANDIDATE])
            return vote_response("confirmed", [LABEL_EVIDENCE])
        # complete：生成一条在终端可见的开放候选。

        args = ("--repo", str(self._repo), "--base", "plain-base", "--head", "plain-head",
                "--intent", CHANGE_INTENT, "--review-pipeline", "--human-review")
        for extra, expected in (((), "completed"), (("--non-interactive",), "awaiting_human")):
            with self.subTest(extra=extra), patch("sys.stdin", io.StringIO("c\nreviewer\n")) as terminal, \
                    patch.object(terminal, "isatty", return_value=True):
                code, result = self._invoke(complete, *args, *extra)
            self.assertEqual(code, 3)
            self.assertEqual(result["human_review"]["status"], expected)
            self.assertNotIn("repair", result)
    # test_initial_pipeline_prompts_only_in_an_interactive_terminal：验证默认提示和显式保存后退出。
