"""验证人工决定的跨进程恢复、版本绑定和门禁。"""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from code_review.__main__ import main
from code_review.git_input import InputError
from contract_fixture import CHANGE_INTENT, create_contract_demo
from test_parallel_review import CANDIDATE, build_review_graph, response
from test_review_pipeline import LABEL_EVIDENCE, vote_response

try:
    from code_review.human_review import CHECKPOINT_NAME, resume_human_review, start_human_review
except ModuleNotFoundError as exc:
    if exc.name not in {"langgraph", "langgraph.checkpoint.sqlite", "sqlite_vec"}:
        raise
    start_human_review = None


@unittest.skipIf(build_review_graph is None or start_human_review is None, "需要图、SQLite 和模型依赖")
class HumanReviewTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self._root = Path(temporary.name)
    # setUp：准备隔离的报告和检查点目录。

    def _call_resume(self, directory: Path, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "code_review", "--resume-human-review", str(directory), *args],
            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, encoding="utf-8", timeout=30,
            env={**os.environ, "DEEPSEEK_API_KEY": "", "PYTHONIOENCODING": "utf-8"},
        )
    # _call_resume：在不带 API Key 的新 Python 进程中查看或恢复真实检查点。

    def test_cli_resumes_across_processes_and_validates_fixed_head(self) -> None:
        repo = self._root / "contract"
        create_contract_demo(repo)

        def complete(messages, tools=None):
            if "本工作者的审查侧重点" in messages[0]["content"]:
                return response(findings=[CANDIDATE])
            return vote_response("confirmed", [LABEL_EVIDENCE])
        # complete：给真实机器主图提供一条已确认候选。

        client = Mock(model_name="offline", complete=Mock(side_effect=complete))
        output = io.StringIO()
        args = ["code_review", "--repo", str(repo), "--base", "plain-base", "--head", "plain-head",
                "--intent", CHANGE_INTENT, "--review-pipeline", "--human-review",
                "--non-interactive", "--reports-dir", str(self._root)]
        with patch("sys.argv", args), redirect_stdout(output), redirect_stderr(io.StringIO()), \
                patch.dict("os.environ", {"DEEPSEEK_API_KEY": "offline"}), \
                patch("code_review.model.DeepSeekReviewer", return_value=client):
            self.assertEqual(main(), 3)
        result = json.loads(output.getvalue())
        pending = result["human_review"]
        self.assertEqual(pending["status"], "awaiting_human")
        self.assertEqual([item["id"] for item in pending["candidates"]], ["F0001"])
        machine_report = Path(result["report_paths"]["json"])
        original = machine_report.read_bytes()
        run_dir = machine_report.parent
        self.assertTrue((run_dir / CHECKPOINT_NAME).is_file())

        subprocess.run(["git", "-C", str(repo), "tag", "-f", "plain-head", "guarded-head"],
                       check=True, capture_output=True)
        status = self._call_resume(run_dir)
        self.assertEqual(status.returncode, 3, status.stderr)
        self.assertEqual(json.loads(status.stdout)["head_sha"], pending["head_sha"])

        decision_path = self._root / "decisions.json"
        decision = {"review_id": pending["review_id"], "head_sha": pending["head_sha"], "reviewer": "reviewer",
                    "decisions": [{"finding_id": "F0001", "action": "reject", "reason": "测试用人工驳回"}]}
        for invalid in ({**decision, "head_sha": "another-commit"}, {**decision, "decisions": []}):
            decision_path.write_text(json.dumps(invalid), encoding="utf-8")
            failed = self._call_resume(run_dir, "--decisions", str(decision_path))
            self.assertEqual(failed.returncode, 2, failed.stderr)
        decision_path.write_text(json.dumps(decision), encoding="utf-8")
        resumed = self._call_resume(run_dir, "--decisions", str(decision_path))
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        finished = json.loads(resumed.stdout)
        self.assertEqual(finished["status"], "completed")
        self.assertEqual(finished["review_gate"]["status"], "passed")
        self.assertEqual(finished["original_gate"]["status"], "blocked")
        self.assertEqual(finished["decision"], decision)
        self.assertEqual(machine_report.read_bytes(), original)
        replay = self._call_resume(run_dir, "--decisions", str(decision_path))
        self.assertEqual(replay.returncode, 0, replay.stderr)
        self.assertEqual(json.loads(replay.stdout), finished)
        decision_path.write_text(json.dumps({**decision, "reviewer": "someone else"}), encoding="utf-8")
        conflict = self._call_resume(run_dir, "--decisions", str(decision_path))
        self.assertEqual(conflict.returncode, 2, conflict.stderr)
    # test_cli_resumes_across_processes_and_validates_fixed_head：验证暂停、移动标签、版本拒绝与幂等重放。

    def test_candidate_actions_preserve_independent_blockers(self) -> None:
        directory = self._root / "review-1"
        directory.mkdir()
        gate = {"head_sha": "frozen", "status": "blocked",
                "components": {"ordinary_review": "blocked", "security_review": "blocked", "automated_checks": "blocked"},
                "blockers": [
                    {"source": "ordinary_review", "reason": "unresolved_finding", "finding_id": "F0001"},
                    {"source": "security_review", "reason": "unresolved_finding", "finding_id": "S0001"},
                    {"source": "security_review", "reason": "open_finding", "finding_id": "S0002"},
                    {"source": "automated_checks", "reason": "failed", "check": "build"},
                ]}
        state = {"review_id": directory.name, "review_gate": gate, "report_paths": {},
                 "uncertain_findings": [{"id": "F0001"}],
                 "security_review": {"uncertain_findings": [{"id": "S0001"}], "findings": [{"id": "S0002"}]}}
        self.assertEqual(start_human_review(state, directory)["status"], "awaiting_human")
        path = self._root / "decisions.json"
        path.write_text(json.dumps({
            "review_id": directory.name, "head_sha": "frozen", "reviewer": "reviewer",
            "decisions": [{"finding_id": finding_id, "action": action, "reason": "离线验证"}
                          for finding_id, action in (("F0001", "reject"), ("S0001", "confirm"), ("S0002", "request_fix"))],
        }), encoding="utf-8")
        result = resume_human_review(str(directory), str(path))
        self.assertEqual(result["review_gate"]["components"]["ordinary_review"], "passed")
        self.assertEqual(result["review_gate"]["blockers"], [
            {"source": "security_review", "reason": "open_finding", "finding_id": "S0001"},
            {"source": "security_review", "reason": "open_finding", "finding_id": "S0002"},
            {"source": "automated_checks", "reason": "failed", "check": "build"},
        ])
    # test_candidate_actions_preserve_independent_blockers：候选决定不会解除构建失败。

    def test_machine_failure_alone_has_no_human_checkpoint(self) -> None:
        gate = {"blockers": [{"source": "automated_checks", "reason": "failed", "check": "build"}]}
        self.assertIsNone(start_human_review({"review_gate": gate}, self._root))
        self.assertFalse((self._root / CHECKPOINT_NAME).exists())
        with self.assertRaises(InputError):
            resume_human_review(str(self._root), None)
    # test_machine_failure_alone_has_no_human_checkpoint：仅自动检查失败时没有可提交的候选决定。
