"""验证固定材料的评测运行和人工标注统计。"""

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from code_review.evidence_check import PLAN_PROMPT
from code_review.evaluation import MODES, run_evaluation, score_evaluation
from code_review.git_input import InputError, run_git


class EvaluationTests(unittest.TestCase):
    def test_both_modes_use_frozen_inputs_and_keep_truth_out_of_requests(self) -> None:
        reply = {"raw_response": '{"findings":[]}', "finish_reason": "stop", "model": "offline",
                 "model_elapsed_seconds": 0.01, "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
                 "tool_calls": [], "invalid_tool_calls": []}

        def complete(messages, tools=None):
            if messages[0]["content"].startswith(PLAN_PROMPT):
                return {**reply, "raw_response": '{"queries":[],"reason":"离线评测流程测试"}'}
            return reply
        # complete：模拟工具模式的空候选和有效的补查计划。

        client = Mock(model_name="offline", complete=Mock(side_effect=complete))
        with tempfile.TemporaryDirectory() as temporary, redirect_stdout(StringIO()):
            directory = Path(temporary)
            report = run_evaluation(client, directory, "evaluation")
            self.assertEqual(len(report["runs"]), 8)
            self.assertTrue(all(run["status"] == "completed" for run in report["runs"]))
            self.assertEqual(json.loads((directory / "evaluation.json").read_text(encoding="utf-8")), report)
            for case in report["cases"]:
                inputs = case["inputs"]
                files = run_git(Path(inputs["repo"]), "ls-tree", "--name-only", inputs["head"]).splitlines()
                self.assertEqual(set(files), {b"REVIEW.md", b"order.cpp", b"quantity.cpp", b"shipping.cpp"})
                runs = [run for run in report["runs"] if run["case"] == case["id"]]
                self.assertEqual({run["mode"] for run in runs}, set(MODES))
                for run in runs:
                    raw = json.loads((directory / run["report"]).read_text(encoding="utf-8"))
                    self.assertEqual((raw["base_sha"], raw["head_sha"]), (inputs["base"], inputs["head"]))
            sent = str(client.complete.call_args_list)
            for case in report["cases"]:
                for issue, explanation in case["expected"].items():
                    self.assertNotIn(issue, sent)
                    self.assertNotIn(explanation, sent)
    # test_both_modes_use_frozen_inputs_and_keep_truth_out_of_requests：真实图对照相同快照，真值留在评测侧。

    def test_scores_known_defects_once_and_excludes_incomplete_pairs(self) -> None:
        template = {"status": "completed", "candidate_ids": [], "finding_ids": [], "uncertain_ids": [],
                    "total_tokens": 10, "model_attempts": 1, "tool_attempts": 0, "wall_seconds": 1.0}
        runs = [
            {**template, "case": case, "mode": mode}
            for case in ("defect", "clean", "incomplete")
            for mode in MODES
        ]
        runs[0].update(candidate_ids=["F1", "F2", "F3"], finding_ids=["F1", "F2", "F3"])
        runs[1].update(candidate_ids=["F1", "F2"], finding_ids=["F1"])
        runs[-1].update(status="incomplete", total_tokens=None, uncertain_ids=["F1"], candidate_ids=["F1"])
        report = {
            "suite": "evaluation", "status": "completed", "requested_model": "offline", "runs": runs,
            "cases": [{"id": "defect", "expected": {"bug": "已知问题"}},
                      {"id": "clean", "expected": {}}, {"id": "incomplete", "expected": {"other": "另一个问题"}}],
        }
        labels = {"defect/single-tools": {"F1": "bug", "F2": "bug", "F3": "false_positive"},
                  "defect/pipeline": {"F1": "bug", "F2": "false_positive"}}
        summary = score_evaluation(report, labels)
        self.assertEqual(summary["paired_cases"], ["defect", "clean"])
        single, pipeline = (summary["totals"][mode] for mode in MODES)
        self.assertEqual((single["known_detected"], single["duplicates"], single["false_positive_reports"]), (1, 1, 1))
        self.assertEqual((pipeline["known_detected"], pipeline["known_missed"], pipeline["false_positive_reports"]),
                         (1, 0, 0))
        self.assertEqual(summary["runs"][1]["discovery_quality"]["false_positive_reports"], 1)
        self.assertIsNone(pipeline["total_tokens"])
        self.assertEqual(pipeline["runs_missing_usage"], 1)
        self.assertEqual(pipeline["wall_seconds"], 3.0)
        self.assertEqual(score_evaluation(report, {})["paired_cases"], ["clean"])
        with self.assertRaises(InputError):
            score_evaluation(report, {"defect/pipeline": {"F9": "bug"}})
    # test_scores_known_defects_once_and_excludes_incomplete_pairs：防止重复计分、漏计成本和混入未决结果。
