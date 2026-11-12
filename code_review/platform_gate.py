"""读取 Gitee 的准入状态、固定版本的 CI 检查与风险审批。"""

from .approval import _identity, classify_risk
from .gitee_pr import GiteePullRequest, list_commit_check_runs, list_pr_comments
from .git_input import InputError, prepare_review


def gitee_platform_gate(payload: dict) -> dict:
    allowed, mergeable = payload.get("can_merge_check"), payload.get("mergeable")
    reason = None
    if type(allowed) is not bool or type(mergeable) is not bool:
        reason = "status_unavailable"
    elif not allowed or not mergeable:
        reason = "not_ready"
    result = {"status": "passed" if reason is None else "blocked",
              "can_merge_check": allowed, "mergeable": mergeable, "blockers": []}
    for group, field in (("assignees", "accepted_reviewers"), ("testers", "accepted_testers")):
        members = payload.get(group)
        result[field] = sorted({item["login"] for item in members if isinstance(item, dict)
                                and item.get("accept") is True and isinstance(item.get("login"), str)}) \
            if isinstance(members, list) else []
    if reason is not None:
        result["blockers"].append({"source": "gitee_platform", "reason": reason})
    return result
# gitee_platform_gate：记录 Gitee 当前准入状态及原生审查和测试的通过者。


def gitee_ci_gate(pr: GiteePullRequest, required: list[str]) -> dict:
    evidence, blockers = [], []
    for name in required:
        item = {"name": name}
        reason = None
        try:
            runs = list_commit_check_runs(pr, name)
            latest = max((run for run in runs if run.get("name") == name), key=lambda run: run["id"], default=None)
            if latest is None:
                reason = "missing"
            else:
                item.update({field: latest.get(field) for field in ("id", "head_sha", "status", "conclusion")})
                if item["head_sha"] != pr["head_sha"]:
                    reason = "head_mismatch"
                elif item["status"] != "completed":
                    reason = "not_completed"
                elif item["conclusion"] != "success":
                    reason = "not_successful"
        except InputError as exc:
            reason = "read_failed"
            item["error"] = str(exc)
        if reason is not None:
            blockers.append({"source": "gitee_ci", "check": name, "reason": reason})
            item["reason"] = reason
        evidence.append(item)
    return {"status": "blocked" if blockers else "passed", "head_sha": pr["head_sha"],
            "checks": evidence, "blockers": blockers}
# gitee_ci_gate：逐项读取固定源提交的最新同名检查，只有完成且成功才放行。


def _versioned_approvals(pr: GiteePullRequest, reviewers: list[str]) -> list[dict]:
    latest = {}
    pair = [pr["head_sha"], pr["target_sha"]]
    for comment in list_pr_comments(pr):
        user = comment.get("user")
        login = user.get("login") if isinstance(user, dict) else None
        body = comment.get("body")
        if not isinstance(login, str) or login.lower() not in reviewers or not isinstance(body, str):
            continue
        login = login.lower()
        words = body.split()
        if not words or words[0] not in {"/approve-merge", "/revoke-merge"} or words[1:] != pair:
            continue
        if login not in latest or comment["id"] > latest[login]["comment_id"]:
            latest[login] = {"reviewer": login, "comment_id": comment["id"], "action": words[0]}
    return [{key: item[key] for key in ("reviewer", "comment_id")} for item in latest.values()
            if item["action"] == "/approve-merge"]
# _versioned_approvals：使用 Gitee 的评论发布者身份，对同一源和目标版本保留每人的最新决定。


def gitee_risk_gate(repo: str, pr: GiteePullRequest, preview_sha: str, policy: dict, author: object) -> dict:
    source, target = pr["head_sha"], pr["target_sha"]
    result = {"source_sha": source, "target_sha": target, "approvals": [], "blockers": []}
    try:
        paths = prepare_review(repo, target, preview_sha, "确定待合入组合的变更路径")["changed_files"]
        risk = classify_risk(paths, policy, _identity(author))
        required = risk["required_approvals"]
        result.update(risk=risk, remaining_approvals=required)
        if not required:
            return {**result, "status": "not_required"}
        result["approval_command"] = f"/approve-merge {source} {target}"
        approvals = _versioned_approvals(pr, policy["reviewers"])
        remaining = max(0, required - len(approvals))
        result.update(approvals=approvals, remaining_approvals=remaining)
        if remaining:
            result["blockers"].append({"source": "risk_approval", "reason": "missing_approvals", "remaining": remaining})
        result["status"] = "blocked" if remaining else "approved"
    except InputError as exc:
        result.update(status="blocked", error=str(exc))
        result["blockers"].append({"source": "risk_approval", "reason": "evidence_unavailable"})
    return result
# gitee_risk_gate：按实际待合入路径和 Gitee 作者计算名额，汇总绑定两端版本的审批。
