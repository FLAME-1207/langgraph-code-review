"""在新提交上复查旧问题，并保留尚未解决的阻塞。"""

from hashlib import sha256
import json
from pathlib import Path
import re

from .approval import APPROVAL_DB
from .context import read_committed_text
from .findings import FIELDS, candidate_errors, reject_constant, unique_object
from .gitee_pr import GiteePullRequest
from .git_input import InputError, prepare_review, resolve_commit, resolve_repository, run_git
from .tool_loop import aggregate_usage
from .verification import (MAX_VERIFICATION_MODEL_CALLS, MAX_VERIFICATION_TOOL_CALLS,
                           PER_CANDIDATE_MODEL_CALLS, PER_CANDIDATE_TOOL_CALLS, verify_candidate)
from .verification_output import VERIFICATION_PROMPT


MAX_ROUNDS = 3
MAX_REPORT_BYTES = 8 * 1024 * 1024
PROMPT_VERSION = "incremental-verification-v1"
PROMPT = VERIFICATION_PROMPT + """
这里的候选来自较早的提交，原行号仅用于定位历史问题。base 是上次评审的 head，head 是本次新提交。
查证原候选的触发条件与影响在本次 head 是否仍成立。若新提交确实消除了原问题，使用 rejected 并引用新 head 中能说明修复成立的源码。
找不到旧代码、代码挪动或文件被删除本身不足以证明修好。请核对替代路径，证据不足给 uncertain。"""


def _frozen_sha(value: object) -> str:
    if not isinstance(value, str) or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", value) is None:
        raise InputError("旧报告缺少完整的固定提交哈希。")
    return value
# _frozen_sha：拒绝把旧报告中的分支名或缩写当作冻结版本。


def load_incremental_source(report_path: str, repo_path: str | None, new_head: str, *,
                            security: bool, checks: bool, approval: bool, gitee_pr: GiteePullRequest | None = None) -> dict:
    """校验旧报告、版本关系和本轮必需阶段。"""
    path = Path(report_path).expanduser().resolve()
    with path.open("rb") as stream:
        raw = stream.read(MAX_REPORT_BYTES + 1)
    if len(raw) > MAX_REPORT_BYTES:
        raise InputError("增量复审来源报告超过 8 MiB。")
    try:
        report = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object, parse_constant=reject_constant)
    except (ValueError, RecursionError) as exc:
        raise InputError("增量复审来源报告必须是有效的 UTF-8 JSON。") from exc
    if not isinstance(report, dict) or report.get("report_kind") != "pipeline":
        raise InputError("增量复审需要主图生成的 review.json。")
    source_id, repo_name = report.get("review_id"), repo_path or report.get("repo")
    if not isinstance(source_id, str) or not source_id or not isinstance(repo_name, str) or not repo_name:
        raise InputError("旧报告缺少评审编号或仓库路径。")
    old_head = _frozen_sha(report.get("head_sha"))
    if gitee_pr is not None:
        old_pr = report.get("gitee_pr")
        if (not isinstance(old_pr, dict) or old_pr.get("head_sha") != old_head
                or not isinstance(old_pr.get("repository"), str)
                or old_pr["repository"].casefold() != gitee_pr["repository"].casefold()
                or type(old_pr.get("number")) is not int or old_pr["number"] != gitee_pr["number"]):
            raise InputError("Gitee 增量复审需要同一个 PR 的旧评审报告。")
        if any(old_pr.get(key) != gitee_pr[key] for key in ("target_ref", "merge_base_sha")):
            raise InputError("Gitee PR 的目标分支或共同祖先已改变，请从完整 PR 差异重新评审。")
    gate = report.get("review_gate")
    if not isinstance(gate, dict) or gate.get("head_sha") != old_head or not isinstance(gate.get("blockers"), list):
        raise InputError("旧报告缺少同一 head 的机器门禁。")
    if any(not isinstance(item, dict) for item in gate["blockers"]):
        raise InputError("旧报告的阻塞项无效。")
    if ("security_gate" in report and not security) or ("check_gate" in report and not checks):
        raise InputError("本轮需再次启用旧报告中的安全评审和自动检查。")
    if (path.parent / APPROVAL_DB).is_file() and not approval:
        raise InputError("旧运行启用了审批，本轮需重新提供风险策略和作者。")
    repo = resolve_repository(repo_name)
    head = resolve_commit(repo, new_head)
    if gitee_pr is not None and head != gitee_pr["head_sha"]:
        raise InputError("新提交与 Gitee PR 的固定 head 不一致。")
    if head == old_head or old_head.encode() not in run_git(repo, "merge-base", "--all", old_head, head,
                                                           allow_no_matches=True).splitlines():
        raise InputError("新 head 必须是旧报告 head 之后的不同提交。")

    previous = report.get("incremental_review", {})
    if not isinstance(previous, dict) or type(previous.get("round", 0)) is not int:
        raise InputError("旧报告的复审轮次无效。")
    round_number = previous.get("round", 0) + 1
    if not 1 <= round_number <= MAX_ROUNDS:
        raise InputError(f"已达到 {MAX_ROUNDS} 轮增量复审上限，请转人工处理。")
    root_base = _frozen_sha(previous.get("root_base_sha", report.get("base_sha")))
    if gitee_pr is not None and root_base != gitee_pr["merge_base_sha"]:
        raise InputError("旧报告的评审起点与 PR 共同祖先不一致。")
    issues = _load_issues(report, path, repo, old_head)
    risk_paths = prepare_review(repo, root_base, head, "确定整个变更的风险范围")["changed_files"] if approval else []
    return {"source_report": str(path), "source_report_sha256": sha256(raw).hexdigest(),
            "source_review_id": source_id, "repo": str(repo), "base_sha": old_head, "head_sha": head,
            "root_base_sha": root_base, "round": round_number, "issues": issues, "risk_changed_files": risk_paths}
# load_incremental_source：冻结新旧版本，继承必需阶段和待复审问题。


def _load_issues(report: dict, path: Path, repo: Path, old_head: str) -> list[dict]:
    """读入旧报告中的开放候选及跨轮仍待处理的问题。"""
    gate = report["review_gate"]
    if (path.parent / "human-review.sqlite3").is_file():
        from .human_review import resume_human_review
        human = resume_human_review(str(path.parent), None)
        if human["review_id"] != report["review_id"] or human["head_sha"] != old_head:
            raise InputError("旧报告的人工处理记录与其版本不符。")
        gate = human["review_gate"]
    pending_ids = [item["finding_id"] for item in gate["blockers"] if "finding_id" in item]
    if any(not isinstance(item, str) for item in pending_ids):
        raise InputError("旧报告中的候选编号无效。")
    pending = set(pending_ids)
    history = report.get("incremental_review", {}).get("issues", [])
    if not isinstance(history, list) or any(
        not isinstance(item, dict) or item.get("outcome") not in ("resolved", "still_present", "unresolved")
        for item in history
    ):
        raise InputError("旧报告的跨轮问题记录无效。")
    issues = [{key: item.get(key) for key in ("issue_id", "finding", "evidence_head_sha")}
              for item in history if item["outcome"] != "resolved"]
    known_issues = [item.get("issue_id") for item in gate["blockers"] if item.get("source") == "incremental_review"]
    if known_issues != [item["issue_id"] for item in issues]:
        raise InputError("旧报告的跨轮问题记录与门禁不一致。")
    candidates = []
    for branch in (report, report.get("security_review", {})):
        if not isinstance(branch, dict):
            raise InputError("旧报告的候选分支无效。")
        for field in ("findings", "uncertain_findings"):
            records = branch.get(field, [])
            if not isinstance(records, list):
                raise InputError("旧报告的候选列表无效。")
            candidates.extend(item for item in records if isinstance(item, dict) and isinstance(item.get("id"), str)
                              and item["id"] in pending)
    if len(candidates) != len(pending) or {item["id"] for item in candidates} != pending:
        raise InputError("旧报告中的待处理候选与门禁不一致。")
    issues.extend({"issue_id": f"{report['review_id']}/{item['id']}", "finding": item, "evidence_head_sha": old_head}
                  for item in candidates)
    seen = set()
    for issue in issues:
        finding, issue_id = issue["finding"], issue["issue_id"]
        if (not isinstance(issue_id, str) or not issue_id or issue_id in seen or not isinstance(finding, dict)
                or not FIELDS <= finding.keys() or not isinstance(finding.get("path"), str)
                or not isinstance(finding.get("id"), str)):
            raise InputError("旧报告中的候选内容或问题编号无效。")
        source = read_committed_text(repo, _frozen_sha(issue["evidence_head_sha"]), finding["path"])
        if candidate_errors({key: finding[key] for key in FIELDS}, {finding["path"]: source}):
            raise InputError("旧候选的源码证据与原提交不符。")
        seen.add(issue_id)
    return issues
# _load_issues：保留稳定问题编号，并回到原提交校验旧证据。


def recheck_issues(state: dict, *, source: dict, client) -> dict:
    """用固定新版本复查旧问题，将未清除项加入本轮机器门禁。"""
    if (state["base_sha"], state["head_sha"]) != (source["base_sha"], source["head_sha"]):
        raise InputError("主图中的固定版本与增量复审输入不符。")
    repo = Path(state["repo"])
    model_attempts = tool_attempts = 0
    issue_count = len(source["issues"])
    model_limit = issue_count * PER_CANDIDATE_MODEL_CALLS if source.get("repair_loop") else MAX_VERIFICATION_MODEL_CALLS
    tool_limit = issue_count * PER_CANDIDATE_TOOL_CALLS if source.get("repair_loop") else MAX_VERIFICATION_TOOL_CALLS
    issues = []
    for item in source["issues"]:
        finding = item["finding"]
        result = None
        outcome, reason = "unresolved", "新提交无源码差异，旧问题仍待处理。"
        if state["changed_files"]:
            remaining = model_limit - model_attempts
            reason = "旧问题复审预算已用完。"
            if remaining > 0:
                context = {**state, "coverage": "changed_files_only"}
                path = finding["path"]
                try:
                    if not any(file["path"] == path for file in state["source_context"]):
                        context["source_context"] = [*state["source_context"], {
                            "path": path, "base_content": read_committed_text(repo, state["base_sha"], path),
                            "head_content": read_committed_text(repo, state["head_sha"], path),
                        }]
                except InputError as exc:
                    reason = str(exc)
                else:
                    result = verify_candidate(context, finding, client, min(PER_CANDIDATE_MODEL_CALLS, remaining),
                                              min(PER_CANDIDATE_TOOL_CALLS, tool_limit - tool_attempts),
                                              system_prompt=PROMPT)
                    model_attempts += result["model_attempts"]
                    tool_attempts += result["tool_attempts"]
                    reason = result["reason"]
                    if result["status"] == "completed" and result["verification_status"] != "uncertain":
                        if any(quote["commit_sha"] == state["head_sha"] for quote in result["evidence"]):
                            outcome = "resolved" if result["verification_status"] == "rejected" else "still_present"
                        else:
                            reason = "缺少本轮 head 的源码引文，保留旧问题。"
        issues.append({**item, "outcome": outcome, "reason": reason, "verification": result})

    blockers = [{"source": "incremental_review", "reason": item["outcome"], "issue_id": item["issue_id"]}
                for item in issues if item["outcome"] != "resolved"]
    gate = state["review_gate"]
    gate = {**gate, "status": "blocked" if blockers else gate["status"],
            "components": {**gate["components"], "incremental_review": "blocked" if blockers else
                           ("passed" if issues else "not_applicable")},
            "blockers": [*gate["blockers"], *blockers]}
    history = [entry for item in issues if item["verification"] for entry in item["verification"]["model_history"]]
    return {
        "incremental_review": {
            **{key: source[key] for key in ("source_report", "source_report_sha256", "source_review_id",
                                             "root_base_sha", "round", "base_sha", "head_sha")},
            "prompt_version": PROMPT_VERSION, "issues": issues, "model_attempts": model_attempts,
            "tool_attempts": tool_attempts, "usage": aggregate_usage(history) if history else None,
        },
        "review_gate": gate,
    }
# recheck_issues：仅凭新提交的有效源码反证解除旧问题阻塞，保留完整复审记录。
