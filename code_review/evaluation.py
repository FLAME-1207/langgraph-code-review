"""运行固定提交的评审对照实验，并按人工标注汇总质量。"""

import argparse
import json
from pathlib import Path
from subprocess import CalledProcessError
import sys
from time import perf_counter

from .evaluation_cases import prepare_cases
from .findings import reject_constant, unique_object
from .git_input import InputError
from .reports import create_report_dir


MODES = ("single-tools", "pipeline")
EXTRA_LABELS = ("false_positive", "additional_valid")


def _write_json(path: Path, value: dict) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)
# _write_json：原子保存实验进度或评分结果。


def run_evaluation(client, directory: Path, suite: str) -> dict:
    from .review_graph import build_review_graph

    cases = prepare_cases(directory / "fixtures", suite)
    runs = []
    labels = {}
    report = {"suite": suite, "requested_model": client.model_name, "cases": cases, "runs": runs,
              "status": "running", "expected_runs": len(cases) * len(MODES)}
    path = directory / "evaluation.json"
    _write_json(path, report)
    for index, case in enumerate(cases):
        # 交替先跑的模式，避免每个样例都由同一种模式先发请求。
        order = MODES if index % 2 == 0 else MODES[::-1]
        for mode in order:
            pair = f"{case['id']}/{mode}"
            output = create_report_dir(directory / case["id"] / mode)
            started = perf_counter()
            graph = build_review_graph(client, output, with_tools=True, voting=mode == "pipeline")
            result = graph.invoke(case["inputs"])
            elapsed = round(perf_counter() - started, 3)
            final = [item["id"] for item in result["findings"]]
            candidates = [item["id"] for item in result.get("candidates", result["findings"])]
            uncertain = [item["id"] for item in result.get("uncertain_findings", [])]
            usage = result.get("usage") or {}
            run = {
                "case": case["id"], "mode": mode, "status": result["status"],
                "prompt_version": result["prompt_version"], "candidate_ids": candidates, "finding_ids": final,
                "uncertain_ids": uncertain, "model_attempts": result["model_attempts"],
                "tool_attempts": result["tool_attempts"], "total_tokens": usage.get("total_tokens"),
                "wall_seconds": elapsed, "report": str(output.relative_to(directory) / "review.json"),
            }
            runs.append(run)
            _write_json(path, report)
            labels[pair] = dict.fromkeys(candidates)
            _write_json(directory / "labels.json", labels)
            tokens = run["total_tokens"]
            print(f"{pair}  {run['status']}  结果 {len(final)}  待定 {len(uncertain)}  "
                  f"token {tokens if tokens is not None else '未知'}  {elapsed:.3f}s", flush=True)
    report["status"] = "completed"
    _write_json(path, report)
    return report
# run_evaluation：两种模式评审同一组固定版本，留存原报告、开销和评分模板。


def _quality(ids: list[str], labels: dict, expected: dict) -> dict:
    matched = [labels[finding] for finding in ids if labels[finding] in expected]
    return {
        "known_detected": sorted(set(matched)),
        "known_missed": sorted(expected.keys() - set(matched)),
        "duplicates": len(matched) - len(set(matched)),
        "false_positive_reports": sum(labels[finding] == "false_positive" for finding in ids),
        "additional_valid_reports": sum(labels[finding] == "additional_valid" for finding in ids),
    }
# _quality：每个已知缺陷最多计一次检出，另外记录重复、误报和额外有效报告。


def score_evaluation(report: dict, labels: dict) -> dict:
    if not isinstance(labels, dict):
        raise InputError("labels.json 必须是以样例和模式为键的对象。")
    keys = {f"{run['case']}/{run['mode']}" for run in report["runs"]}
    if set(labels) - keys:
        raise InputError("labels.json 包含不存在的评测运行。")
    cases = {case["id"]: case["expected"] for case in report["cases"]}
    by_case = {case: {} for case in cases}
    runs = []
    for run in report["runs"]:
        case, mode = run["case"], run["mode"]
        expected = cases[case]
        given = labels.get(f"{case}/{mode}", {})
        if not isinstance(given, dict):
            raise InputError(f"{case}/{mode} 的标注必须是以候选编号为键的对象。")
        candidates = run["candidate_ids"]
        if set(given) - set(candidates):
            raise InputError(f"{case}/{mode} 的标注包含不存在的候选编号。")
        allowed = {*expected, *EXTRA_LABELS}
        for label in given.values():
            if label is not None and (not isinstance(label, str) or label not in allowed):
                raise InputError(f"{case}/{mode} 有无效标注，请使用该样例的缺陷 ID 或规定分类。")
        result = {**run, "quality_status": "incomplete_run"}
        if run["status"] == "completed" and not run["uncertain_ids"]:
            result["quality_status"] = "pending_labels"
            if all(given.get(finding) is not None for finding in candidates):
                result.update(
                    quality_status="scored",
                    discovery_quality=_quality(candidates, given, expected),
                    final_quality=_quality(run["finding_ids"], given, expected),
                )
        by_case[case][mode] = result
        runs.append(result)
    paired = [
        case for case, results in by_case.items()
        if all(results.get(mode, {}).get("quality_status") == "scored" for mode in MODES)
    ]
    totals = {}
    for mode in MODES:
        all_runs = [run for run in runs if run["mode"] == mode]
        quality = [by_case[case][mode]["final_quality"] for case in paired]
        tokens = [run["total_tokens"] for run in all_runs]
        totals[mode] = {
            "runs": len(all_runs), "paired_cases": len(paired),
            "known_issues": sum(len(cases[case]) for case in paired),
            "known_detected": sum(len(item["known_detected"]) for item in quality),
            "known_missed": sum(len(item["known_missed"]) for item in quality),
            "false_positive_reports": sum(item["false_positive_reports"] for item in quality),
            "duplicates": sum(item["duplicates"] for item in quality),
            "additional_valid_reports": sum(item["additional_valid_reports"] for item in quality),
            "model_attempts": sum(run["model_attempts"] for run in all_runs),
            "tool_attempts": sum(run["tool_attempts"] for run in all_runs),
            "total_tokens": sum(tokens) if tokens and all(token is not None for token in tokens) else None,
            "runs_missing_usage": sum(token is None for token in tokens),
            "wall_seconds": round(sum(run["wall_seconds"] for run in all_runs), 3),
        }
    return {"suite": report["suite"], "requested_model": report["requested_model"], "status": report["status"],
            "paired_cases": paired, "totals": totals, "runs": runs}
# score_evaluation：按人工判定汇总两种模式的成对质量指标，并保留全部运行的成本。


def main() -> int:
    parser = argparse.ArgumentParser(description="评测单路工具评审与多 Agent 复核")
    parser.add_argument("--suite", choices=("evaluation", "regression"), default="evaluation")
    parser.add_argument("--reports-dir", default="reports/evaluation")
    parser.add_argument("--score", metavar="RUN_DIR", help="读取运行记录和人工标注，生成质量对比")
    args = parser.parse_args()
    try:
        if args.score:
            directory = Path(args.score).resolve()
            report = json.loads((directory / "evaluation.json").read_text(encoding="utf-8"))
            labels = json.loads((directory / "labels.json").read_text(encoding="utf-8"),
                                object_pairs_hook=unique_object, parse_constant=reject_constant)
            summary = score_evaluation(report, labels)
            _write_json(directory / "quality.json", summary)
            paired = len(summary["paired_cases"])
            print(f"已评分样例 {paired}/{len(report['cases'])}")
            for mode, metrics in summary["totals"].items():
                quality = (
                    f"检出 {metrics['known_detected']}/{metrics['known_issues']}  "
                    f"漏报 {metrics['known_missed']}  误报 {metrics['false_positive_reports']}  "
                    f"重复 {metrics['duplicates']}"
                ) if paired else "待评分"
                tokens = metrics["total_tokens"]
                print(f"{mode}  {quality}  token {tokens if tokens is not None else '未知'}  "
                      f"{metrics['wall_seconds']:.3f}s（全部运行）")
            print(f"评分记录 {directory / 'quality.json'}")
            return 0
        from .__main__ import _make_model_client

        client = _make_model_client()
        directory = create_report_dir(args.reports_dir)
        print(f"评测目录 {directory}", flush=True)
        report = run_evaluation(client, directory, args.suite)
        print(f"评测记录 {directory / 'evaluation.json'}")
        print(f"人工标注 {directory / 'labels.json'}")
        return 0 if all(run["status"] == "completed" for run in report["runs"]) else 3
    except (OSError, ValueError, CalledProcessError) as exc:
        print(f"评测未完成，{exc}", file=sys.stderr)
        return 2
# main：运行评测或读取已有标注评分，终端只打印关键字段和文件位置。


if __name__ == "__main__":
    raise SystemExit(main())
