"""验证短命令复用既有入口和报告格式。"""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from code_review.evidence_check import PLAN_PROMPT
from code_review.git_input import resolve_commit
from code_review.workflow import CONFIG_PATH, main
from contract_fixture import CHANGE_INTENT, create_contract_demo


class WorkflowTests(unittest.TestCase):
    def test_setup_saves_credentials_once_and_webhook_reuses_them(self) -> None:
        with tempfile.TemporaryDirectory() as name, patch.dict(os.environ, {}, clear=True):
            config = Path(name) / CONFIG_PATH.name
            stdout = StringIO()
            secrets = ("offline-webhook-password", "offline-token", "offline-model-key")
            with patch("code_review.workflow.CONFIG_PATH", config), patch("sys.stdin.isatty", return_value=True), \
                    patch("code_review.workflow.getpass", side_effect=secrets) as ask, redirect_stdout(stdout):
                self.assertEqual(main(["setup"]), 0)
                self.assertEqual(main(["setup"]), 0)
                self.assertEqual(ask.call_count, 3)
                with patch("code_review.gitee_webhook.main", return_value=0) as launch:
                    self.assertEqual(main(["webhook"]), 0)
            args = launch.call_args.args[0]
            self.assertIn("--publish-contract-ci", args)
            self.assertIn("--publish-comments", args)
            self.assertTrue(args[args.index("--reports-dir") + 1].endswith("gitee-live-webhook"))
            self.assertEqual(os.environ["GITEE_TOKEN"], "offline-token")
            if os.name != "nt":
                self.assertEqual(config.stat().st_mode & 0o777, 0o600)
            self.assertTrue(all(secret not in stdout.getvalue() for secret in secrets))
    # test_setup_saves_credentials_once_and_webhook_reuses_them：验证重复启动沿用本地凭据和报告目录。

    def test_pr_shortcut_keeps_exit_status_and_switches_output_format(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            repo = root / "contract"
            create_contract_demo(repo)
            base, head = (resolve_commit(repo, tag) for tag in ("guarded-base", "guarded-head"))
            config = root / CONFIG_PATH.name
            config.write_text(json.dumps({"repo": str(repo), "reports_dir": str(root / "reports"), "checks": "contract"}),
                              encoding="utf-8")
            pr = {"number": 7, "repository": "example/contract", "state": "open",
                  "head_sha": head, "target_sha": base, "merge_base_sha": base,
                  "url": "https://gitee.com/example/contract/pulls/7"}
            model = Mock(model_name="offline")

            def complete(messages, tools=None):
                payload = ({"queries": [], "reason": "材料足够"} if messages[0]["content"].startswith(PLAN_PROMPT)
                           else {"findings": []})
                return {"raw_response": json.dumps(payload), "model": "offline", "finish_reason": "stop",
                        "tool_calls": [], "invalid_tool_calls": [], "model_elapsed_seconds": 0.01, "usage": None}
            # complete：模拟空候选和成功结束的补查计划。

            model.complete.side_effect = complete
            checks = {"checks": {"build": "passed", "tests": "failed"},
                      "check_results": {"build": {"status": "passed", "exit_code": 0},
                                        "tests": {"status": "failed", "exit_code": 1}},
                      "check_gate": {"head_sha": head, "status": "blocked",
                                     "blockers": [{"check": "tests", "reason": "failed"}]}}
            ci = {"status": "passed", "checks": [{"conclusion": "success"}]}
            compact, structured = StringIO(), StringIO()
            with patch("code_review.workflow.CONFIG_PATH", config), \
                    patch("code_review.gitee_pr.load_gitee_pr", return_value=(str(repo), pr, CHANGE_INTENT)), \
                    patch("code_review.__main__._make_model_client", return_value=model), \
                    patch("code_review.review_graph.run_contract_checks", return_value=checks), \
                    patch("code_review.workflow.gitee_ci_gate", return_value=ci) as platform, \
                    redirect_stderr(StringIO()):
                with redirect_stdout(compact):
                    self.assertEqual(main(["pr", "7"]), 3)
                with redirect_stdout(structured):
                    self.assertEqual(main(["pr", "7", "--json"]), 3)
            rendered = compact.getvalue()
            self.assertIn("PR #7", rendered)
            self.assertIn("阻塞 automated_checks · tests · failed", rendered)
            self.assertIn("Gitee CI cpp-contract · success", rendered)
            self.assertLessEqual(len(rendered.splitlines()), 6)
            self.assertEqual(platform.call_args.args, (pr, ["cpp-contract"]))
            report = json.loads(structured.getvalue())
            self.assertEqual(report["gitee_ci"], ci)
            self.assertTrue(Path(report["report_paths"]["markdown"]).is_file())
    # test_pr_shortcut_keeps_exit_status_and_switches_output_format：走真实图和 CLI，核对报告及阻塞输出。
