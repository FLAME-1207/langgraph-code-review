"""为固定的 Gitee PR 源提交运行并发布 C++ 契约检查。"""

import argparse
import json
import os
from pathlib import Path
import sys

from .checks import run_contract_checks
from .gitee_pr import GiteePullRequest, load_gitee_pr, post_commit_check_run
from .git_input import InputError
from .reports import create_report_dir


CHECK_NAME = "cpp-contract"


def run_contract_ci(repo: str, pr: GiteePullRequest, directory: Path) -> dict:
    if pr["state"] != "open":
        raise InputError("只对开放的 Gitee PR 执行契约检查。")
    head_repository = pr.get("head_repository")
    if not isinstance(head_repository, str) or head_repository.casefold() != pr["repository"].casefold():
        raise InputError("本机契约检查只执行同仓库 PR。")
    if not os.environ.get("GITEE_TOKEN", "").strip():
        raise InputError("发布 Gitee 检查项需要设置 GITEE_TOKEN。")

    result = run_contract_checks({"repo": repo, "head_sha": pr["head_sha"]})
    conclusion = "success" if result["check_gate"]["status"] == "passed" else "failure"
    build, tests = result["checks"]["build"], result["checks"]["tests"]
    summary = f"源提交 `{pr['head_sha']}` · 构建 `{build}` · 契约测试 `{tests}`"
    path = directory / "contract-ci.json"
    report = {
        "gitee_pr": pr,
        "check_name": CHECK_NAME,
        "conclusion": conclusion,
        **result,
        "publication": {"status": "pending"},
        "report_path": str(path),
    }
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        check_id = post_commit_check_run(pr, CHECK_NAME, conclusion, summary)
        report["publication"] = {"status": "published", "check_run_id": check_id}
    except InputError as exc:
        report["publication"] = {"status": "publish_failed", "error": str(exc)}
    updated = path.with_suffix(".tmp")
    updated.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    updated.replace(path)
    return report
# run_contract_ci：检查固定源提交，先保存本地证据，再发布并记录 Gitee 的结果。


def main() -> int:
    parser = argparse.ArgumentParser(description="运行并发布指定 Gitee PR 的 cpp-contract 检查")
    parser.add_argument("--repo", required=True, help="Gitee 仓库的本地副本")
    parser.add_argument("--gitee-pr", type=int, required=True)
    parser.add_argument("--reports-dir", default="reports/gitee-ci")
    args = parser.parse_args()
    if not os.environ.get("GITEE_TOKEN", "").strip():
        parser.error("请设置有权创建检查项的 GITEE_TOKEN。")
    try:
        repo, pr, _ = load_gitee_pr(args.repo, args.gitee_pr)
        report = run_contract_ci(repo, pr, create_report_dir(args.reports_dir))
    except (InputError, OSError) as exc:
        print(f"Gitee CI 执行失败，{exc}", file=sys.stderr)
        return 1
    fields = ("check_name", "checks", "conclusion", "publication", "report_path")
    print(json.dumps({"head_sha": pr["head_sha"], **{key: report[key] for key in fields}},
                     ensure_ascii=False, indent=2))
    return 0 if report["conclusion"] == "success" and report["publication"]["status"] == "published" else 1
# main：为已有 PR 单次补跑检查，打印提交、检查结论与发布状态。


if __name__ == "__main__":
    raise SystemExit(main())
