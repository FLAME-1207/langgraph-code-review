"""命令行入口：区分材料收集与显式的真实模型审查。"""

import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys

from .approval import APPROVAL_DB, load_risk_policy, read_risk_policy, review_approval, start_approval
from .checks import CHECK_PROFILES, load_check_config, run_configured_checks, run_contract_checks
from .git_input import InputError, prepare_review, resolve_commit, resolve_repository
from .context import collect_context
from .reports import create_report_dir


def _make_model_client():
    from .model import DeepSeekReviewer

    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        raise InputError("请在服务器终端设置 DEEPSEEK_API_KEY；不要把密钥发送到聊天或写进源码。")
    return DeepSeekReviewer(key, os.environ.get("DEEPSEEK_MODEL", "deepseek-flash"))
# _make_model_client：只在需要调用模型的操作中读取凭据和模型设置。


def main(argv: list[str] | None = None, *, present_review=None) -> int:
    """解析参数，按模式收集材料或执行模型审查，输出摘要和准确退出码。"""
    parser = argparse.ArgumentParser(description="固定版本的代码评审与独立复核")
    parser.add_argument("--repo")
    parser.add_argument("--base")
    parser.add_argument("--head")
    parser.add_argument("--intent", help="作者本次修改的目的，不是审查指令")
    parser.add_argument("--gitee-pr", type=int, metavar="NUMBER", help="根据 --repo 的 Gitee origin 读取 PR 提交和描述")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--with-context", action="store_true", help="直接调用函数补充源码和规则")
    mode.add_argument("--graph", action="store_true", help="由 LangGraph 调度输入准备和上下文收集")
    mode.add_argument("--review", action="store_true", help="真实模型单路审查，保存报告；最多一次模型请求")
    mode.add_argument("--review-tools", action="store_true", help="按需仓库查阅，最多4次模型/6次工具调用")
    mode.add_argument("--review-parallel", action="store_true", help="两路并行发现，共用4次模型/6次工具调用上限")
    mode.add_argument("--review-pipeline", action="store_true", help="并行发现与小组投票，最多22次模型/30次工具调用")
    mode.add_argument("--merge-preflight", action="store_true", help="试合并 Gitee PR 的固定提交并检查组合版本")
    mode.add_argument("--verify-report", help="从已有 review.json 独立复核候选，最多8次模型/12次工具调用")
    mode.add_argument("--repair-report", metavar="REVIEW_JSON", help="从已完成人工处理的报告尝试生成一份修复补丁")
    mode.add_argument("--resume-human-review", metavar="RUN_DIR", help="查看或继续该运行目录的人工处理")
    mode.add_argument("--review-approval", metavar="RUN_DIR", help="查看或提交该运行目录的固定版本审批")
    mode.add_argument("--run-checks", nargs="?", const="configured", choices=(*CHECK_PROFILES, "configured"),
                      help="只检查 --head，可指定预设或配合 --checks-config")
    checks = parser.add_mutually_exclusive_group()
    checks.add_argument("--checks-profile", choices=CHECK_PROFILES, help="在 --review-pipeline 中执行预设检查")
    checks.add_argument("--checks-config", help="独立检查或主图使用的构建与测试 JSON")
    parser.add_argument("--security-review", action="store_true", help="主图追加独立安全发现和复核，最多21次模型/28次工具调用")
    parser.add_argument("--human-review", action="store_true", help="为主图的开放和未决候选保存人工处理检查点")
    parser.add_argument("--non-interactive", action="store_true", help="主图只保存人工处理检查点，不在终端提问")
    parser.add_argument("--interactive", action="store_true", help="从已有的人工检查点继续终端交互")
    parser.add_argument("--decisions", help="恢复人工处理时提交的 JSON 文件，省略则只查看状态")
    parser.add_argument("--risk-policy", help="在主图或 Gitee 合并预检启用风险审批，使用调用者提供的策略 JSON")
    parser.add_argument("--require-ci", action="append", metavar="CHECK", help="合并预检所需的 Gitee Check Run 名称，可重复")
    parser.add_argument("--execute-merge", metavar="REVIEW_JSON",
                        help="评审报告和本次预检均通过后，调用 Gitee 接口合并 PR")
    parser.add_argument("--author", help="启用风险审批时提供的本地作者标识")
    parser.add_argument("--approval-file", help="审批 JSON 文件，省略则只查看状态")
    parser.add_argument("--re-review", metavar="REVIEW_JSON", help="用旧主图报告的 head 作为 base，对新提交增量复审")
    parser.add_argument("--repair-file", help="手动指定一个已有 C++ 文件的仓库相对路径，省略时由模型选择")
    parser.add_argument("--push-repair", action="store_true", help="在 Gitee PR 的修复提交通过检查和复审后推送源分支")
    parser.add_argument("--auto-repair", action="store_true", help="人工确认后连续修复 Gitee PR，全部验证通过后推送")
    parser.add_argument("--finding-id", action="append", help="复核指定候选 ID，可重复此选项")
    parser.add_argument("--reports-dir", default="reports", help="审查与检查的本地运行记录根目录")
    args = parser.parse_args(argv)
    if args.auto_repair:
        if (not args.review_pipeline or args.gitee_pr is None or not (args.checks_profile or args.checks_config)
                or args.non_interactive or not sys.stdin.isatty()):
            parser.error("--auto-repair 需要在交互终端同时启用 --review-pipeline、--gitee-pr 和构建测试配置。")
        args.human_review = True
    if args.non_interactive and not args.human_review:
        parser.error("--non-interactive 需要与 --human-review 一起使用。")
    if args.interactive and (args.resume_human_review is None or args.decisions is not None or not sys.stdin.isatty()):
        parser.error("--interactive 需要在交互终端与 --resume-human-review 一起使用。")
    if args.repair_file is not None and args.repair_report is None:
        parser.error("--repair-file 需要与 --repair-report 一起使用。")
    if args.repair_report is not None and (
        len(args.finding_id or []) != 1
        or any(value is not None for value in (args.base, args.head, args.intent))
    ):
        parser.error("--repair-report 需要一个 --finding-id，提交和修改目的来自报告。")
    if args.push_repair and (args.repair_report is None or not (args.checks_profile or args.checks_config)):
        parser.error("--push-repair 需要 --repair-report 以及 --checks-profile 或 --checks-config。")
    if args.merge_preflight and (args.gitee_pr is None or not (args.checks_profile or args.checks_config)):
        parser.error("--merge-preflight 需要 --gitee-pr 以及 --checks-profile 或 --checks-config。")
    if args.gitee_pr is not None and (
        args.gitee_pr <= 0 or not (args.review_pipeline or args.merge_preflight) or not args.repo
        or args.base is not None or args.head is not None or args.finding_id
    ):
        parser.error("--gitee-pr 需要正整数、--repo 和 --review-pipeline 或 --merge-preflight，版本由 PR 决定。")
    if args.re_review is not None and (
        not args.review_pipeline or (args.gitee_pr is None and (
            not all((args.head, args.intent)) or args.base is not None or args.finding_id
        ))
    ):
        parser.error("--re-review 需要 --review-pipeline 和 --gitee-pr，或显式提供 --head 和 --intent。")
    if args.merge_preflight:
        if args.author is not None:
            parser.error("--merge-preflight 使用 Gitee PR 作者身份，请省略 --author。")
    elif (args.risk_policy is None) != (args.author is None) or (
        args.risk_policy is not None and not (args.review_pipeline or args.push_repair)
    ):
        parser.error("--risk-policy 和 --author 需要同时用于 --review-pipeline 或 --push-repair。")
    if args.require_ci and (not args.merge_preflight or len(set(args.require_ci)) != len(args.require_ci)
                            or any(not name.strip() or name != name.strip() for name in args.require_ci)):
        parser.error("--require-ci 需要与 --merge-preflight 一起使用，并提供不重复的检查名称。")
    if args.execute_merge is not None and not (args.merge_preflight and args.require_ci and args.risk_policy):
        parser.error("--execute-merge 需要 --merge-preflight、--require-ci 和 --risk-policy。")
    if args.approval_file is not None and args.review_approval is None:
        parser.error("--approval-file 需要与 --review-approval 一起使用。")
    if args.human_review and not args.review_pipeline:
        parser.error("--human-review 需要与 --review-pipeline 一起使用。")
    if args.decisions is not None and args.resume_human_review is None:
        parser.error("--decisions 需要与 --resume-human-review 一起使用。")
    if args.security_review and not (args.review_pipeline or args.push_repair):
        parser.error("--security-review 需要与 --review-pipeline 或 --push-repair 一起使用。")
    if args.checks_profile and not (args.review_pipeline or args.push_repair or args.merge_preflight):
        parser.error("--checks-profile 需要与 --review-pipeline、--push-repair 或 --merge-preflight 一起使用。")
    if args.checks_config is not None and not (
        args.review_pipeline or args.push_repair or args.merge_preflight or args.run_checks == "configured"
    ):
        parser.error("--checks-config 需要与 --run-checks、--review-pipeline、--push-repair 或 --merge-preflight 一起使用。")
    if args.run_checks == "configured" and args.checks_config is None:
        parser.error("未指定预设时，--run-checks 需要 --checks-config。")
    if args.resume_human_review is not None or args.review_approval is not None:
        if any(value is not None for value in (args.repo, args.base, args.head, args.intent, args.finding_id)):
            parser.error("恢复人工处理使用检查点中的仓库和版本。")
    elif args.run_checks:
        if not args.repo or not args.head or args.base is not None or args.intent is not None or args.finding_id:
            parser.error("独立检查需要 --repo 和 --head。")
    elif args.verify_report or args.repair_report is not None:
        if args.base or args.head or args.intent:
            parser.error("复核使用报告中的固定版本和修改目的，请仅用 --repo 指定仓库位置。")
    elif args.gitee_pr is None and args.re_review is None and (
        not all((args.repo, args.base, args.head, args.intent)) or args.finding_id
    ):
        parser.error("发现模式需要 --repo、--base、--head、--intent。--finding-id 仅用于复核模式。")
    try:
        if args.review_approval is not None:
            approval = review_approval(args.review_approval, args.approval_file)
            print(json.dumps(approval, ensure_ascii=False, indent=2))
            return 3 if approval["review_gate"]["status"] == "blocked" else 0
        if args.human_review or args.resume_human_review is not None:
            try:
                from .human_review import resume_human_review, start_human_review
                from .human_terminal import interact_with_human_review
            except ModuleNotFoundError as exc:
                raise InputError("人工处理依赖未就绪，请在项目虚拟环境中 pip install -r requirements.txt。") from exc
        if args.resume_human_review is not None:
            snapshot = resume_human_review(args.resume_human_review, args.decisions)
            directory = Path(args.resume_human_review).expanduser().resolve()
            if args.interactive:
                snapshot, repair = interact_with_human_review(
                    snapshot, directory, make_client=_make_model_client, reports_root=args.reports_dir,
                )
                if repair is not None:
                    snapshot["repair"] = repair
            if (directory / APPROVAL_DB).is_file():
                snapshot["approval"] = review_approval(directory)
                snapshot["review_gate"] = snapshot["approval"]["review_gate"]
            print(json.dumps(snapshot, ensure_ascii=False, indent=2))
            return 3 if snapshot["review_gate"]["status"] == "blocked" else 0
        config = load_check_config(args.checks_config) if args.checks_config is not None else None
        if args.merge_preflight:
            from .gitee_pr import load_gitee_pr_snapshot
            from .merge_preflight import run_merge_preflight

            policy = read_risk_policy(args.risk_policy) if args.risk_policy is not None else None
            repo, pr, _, payload = load_gitee_pr_snapshot(args.repo, args.gitee_pr)
            if args.execute_merge is not None:
                from .gitee_merge import execute_gitee_merge, read_merge_review

                if not os.environ.get("GITEE_TOKEN", "").strip():
                    raise InputError("执行 Gitee 合并需要有当前 PR 合并权限的 GITEE_TOKEN。")
                review = read_merge_review(args.execute_merge, pr)
            user = payload.get("user")
            author = user.get("login") if isinstance(user, dict) else None
            directory = create_report_dir(args.reports_dir)
            result = run_merge_preflight(repo, pr, directory, config=config, required_ci=args.require_ci,
                                         risk_policy=policy, author=author)
            if args.execute_merge is not None:
                result = execute_gitee_merge(result, review, directory)
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 0 if result["status"] == "merged" else 3
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["status"] == "passed" else 3
        risk = load_risk_policy(args.risk_policy, args.author) if args.risk_policy is not None else None
        if args.run_checks:
            repo = resolve_repository(args.repo)
            head_sha = resolve_commit(repo, args.head)
            directory = create_report_dir(args.reports_dir)
            path = directory / "checks.json"
            snapshot = {"review_id": directory.name, "repo": str(repo), "head_sha": head_sha}
            snapshot.update(run_contract_checks(snapshot) if config is None else run_configured_checks(snapshot, config=config))
            snapshot["status"] = snapshot["check_gate"]["status"]
            snapshot["report_paths"] = {"json": str(path)}
            with path.open("x", encoding="utf-8") as stream:
                json.dump(snapshot, stream, ensure_ascii=False, indent=2)
            print(json.dumps(snapshot, ensure_ascii=False, indent=2))
            return 0 if snapshot["status"] == "passed" else 3
        if (args.review or args.review_tools or args.review_parallel or args.review_pipeline
                or args.verify_report or args.repair_report is not None):
            try:
                from .incremental import load_incremental_source
                from .review_graph import build_review_graph
                from .verification import build_verification_graph
                if args.repair_report is not None:
                    from .repair import load_repair_input, run_repair
            except ModuleNotFoundError as exc:
                raise InputError("模型依赖未就绪，请在项目虚拟环境中 pip install -r requirements.txt。") from exc
            pr = None
            repo, base, head, intent = args.repo, args.base, args.head, args.intent
            if args.gitee_pr is not None:
                from .gitee_pr import load_gitee_pr

                repo, pr, intent = load_gitee_pr(repo, args.gitee_pr, intent)
                base, head = pr["merge_base_sha"], pr["head_sha"]
                if args.auto_repair and (pr["state"] != "open" or not isinstance(pr["head_repository"], str)
                                         or pr["head_repository"].casefold() != pr["repository"].casefold()):
                    raise InputError("连续修复需要同仓库的开放 Gitee PR。")
            source = None
            if args.re_review is not None:
                source = load_incremental_source(
                    args.re_review, repo, head, security=args.security_review,
                    checks=args.checks_profile is not None or config is not None, approval=risk is not None, gitee_pr=pr,
                )
            repair_input = None
            if args.repair_report is not None:
                repair_input = load_repair_input(args.repair_report, args.repo, args.finding_id[0], args.repair_file)
            client = _make_model_client()
            directory = create_report_dir(args.reports_dir)
            print(f"运行记录目录：{directory}", file=sys.stderr, flush=True)
            if repair_input is not None:
                if args.push_repair:
                    from .pr_repair import run_pr_repair

                    result = run_pr_repair(repair_input, client, directory, checks_profile=args.checks_profile,
                                           checks_config=config, security=args.security_review, risk=risk)
                else:
                    result = run_repair(repair_input, client, directory)
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 0 if result["status"] in {"patch_ready", "pushed"} else 3
            if args.verify_report:
                graph = build_verification_graph(client, directory)
                result = graph.invoke({"source_report": args.verify_report, "repo": args.repo, "finding_ids": args.finding_id})
                snapshot = result["snapshot"]
            else:
                graph = build_review_graph(client, directory, with_tools=args.review_tools,
                                           parallel=args.review_parallel, voting=args.review_pipeline,
                                           checks_profile=args.checks_profile, checks_config=config,
                                           security=args.security_review, incremental_source=source, gitee_pr=pr)
                versions = source if source is not None else {"repo": repo, "base_sha": base, "head_sha": head}
                snapshot = graph.invoke({
                    "repo": versions["repo"], "base": versions["base_sha"], "head": versions["head_sha"],
                    "intent": intent,
                })
            summary = {name: snapshot.get(name) for name in (
                "review_id", "status", "validation_status", "finish_reason", "requested_model", "model",
                "usage", "model_attempts", "model_elapsed_seconds", "findings", "validation_errors", "errors", "report_paths",
                "tool_attempts", "context_gaps", "coverage",
            )}
            if args.review_parallel or args.review_pipeline:
                fields = ("status", "validation_status", "model_attempts", "tool_attempts")
                summary["workers"] = {
                    name: {key: result[key] for key in fields}
                    for name, result in snapshot.get("workers", {}).items()
                }
                if "evidence_check" in snapshot:
                    check = snapshot["evidence_check"]
                    summary["evidence_check"] = {key: check[key] for key in (*fields, "plan")}
            if args.verify_report or args.review_pipeline:
                fields = ("verification_summary", "rejected_findings", "uncertain_findings")
                summary.update({key: snapshot[key] for key in fields})
                if args.verify_report:
                    summary["source_review_id"] = snapshot["source_review_id"]
                else:
                    summary.update({key: snapshot[key] for key in ("discovery", "voting")})
                summary["verifications"] = [
                    {key: item[key] for key in ("finding_id", "status", "verification_status", "reason", "evidence", "vote_counts") if key in item}
                    for item in snapshot["verifications"]
                ]
            if "check_gate" in snapshot:
                fields = ("checks_profile", "checks_config", "checks", "check_results", "check_gate")
                summary.update({key: snapshot[key] for key in fields if key in snapshot})
            if "security_review" in snapshot:
                fields = ("head_sha", "prompt_version", "status", "validation_status", "model_attempts", "tool_attempts",
                          "usage", "model_elapsed_seconds", "findings", "rejected_findings", "uncertain_findings",
                          "voting", "verification_summary", "validation_errors", "context_gaps", "errors")
                review = snapshot["security_review"]
                summary["security_review"] = {key: review[key] for key in fields if key in review}
                summary["security_gate"] = snapshot["security_gate"]
            if args.review_pipeline:
                summary["review_gate"] = snapshot["review_gate"]
            if "gitee_pr" in snapshot:
                summary["gitee_pr"] = snapshot["gitee_pr"]
            if "incremental_review" in snapshot:
                incremental = snapshot["incremental_review"]
                summary["incremental_review"] = {**incremental, "issues": [
                    {key: item[key] for key in ("issue_id", "outcome", "reason")} |
                    {"evidence": (item["verification"] or {}).get("evidence", [])}
                    for item in incremental["issues"]
                ]}
            if risk is not None:
                approval_input = snapshot if source is None else {**snapshot, "changed_files": source["risk_changed_files"]}
                summary["approval"] = start_approval(approval_input, directory, *risk)
            human = None
            if args.human_review:
                human = start_human_review(snapshot, directory)
                if human is not None:
                    if sys.stdin.isatty() and not args.non_interactive:
                        human, repair = interact_with_human_review(
                            human, directory, make_client=lambda: client, reports_root=args.reports_dir,
                            auto_repair=args.auto_repair,
                        )
                        if args.auto_repair and human["status"] == "completed":
                            from .pr_repair import run_confirmed_repairs

                            repair_dir = create_report_dir(args.reports_dir)
                            print(f"修复记录目录：{repair_dir}", file=sys.stderr, flush=True)
                            repair = run_confirmed_repairs(snapshot, human, client, repair_dir,
                                                           checks_profile=args.checks_profile, checks_config=config,
                                                           security=args.security_review, risk=risk)
                        if repair is not None:
                            summary["repair"] = repair
                    summary["human_review"] = human
                    summary["review_gate"] = human["review_gate"]
            if risk is not None:
                if human is not None and human["status"] == "completed":
                    summary["approval"] = review_approval(directory)
                summary["review_gate"] = summary["approval"]["review_gate"]
            if present_review is None:
                print(json.dumps(summary, ensure_ascii=False, indent=2))
            else:
                present_review(summary)
            if args.review_pipeline:
                if args.auto_repair and "repair" in summary:
                    return 0 if summary["repair"]["status"] in {"pushed", "no_candidates"} else 3
                return 3 if summary["review_gate"]["status"] == "blocked" else 0
            return 0 if snapshot["status"] in {"completed", "no_changes", "no_candidates"} else 3
        elif args.graph:
            try:
                from .graph import build_graph
            except ModuleNotFoundError as exc:
                raise InputError("图依赖未就绪，请在项目虚拟环境中 pip install -r requirements.txt。") from exc
            snapshot = build_graph().invoke({
                "repo": args.repo, "base": args.base, "head": args.head, "intent": args.intent,
            })
        else:
            snapshot = prepare_review(args.repo, args.base, args.head, args.intent)
            if args.with_context:
                snapshot = collect_context(snapshot)
    except InputError as exc:
        print(f"评审未完成：{exc}", file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error) as exc:
        print(f"本地记录读写失败：{exc}；如已调用模型，请先查看运行目录。", file=sys.stderr)
        return 2
    print(json.dumps(snapshot, ensure_ascii=False, indent=2))
    return 0
# main：解析参数并选择材料模式或真实审查，输出结果与失败退出码。


if __name__ == "__main__":
    raise SystemExit(main())
