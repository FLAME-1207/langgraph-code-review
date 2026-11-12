"""把 AI 补丁应用到固定 PR 提交，复审通过后推送源分支。"""

from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from .approval import APPROVAL_DB, start_approval
from .checks import CheckConfig
from .gitee_pr import GiteePullRequest, gitee_push_url, load_gitee_pr
from .git_input import InputError, decode_text, run_git
from .incremental import MAX_REPORT_BYTES, load_incremental_source
from .repair import RepairState, load_repair_input, run_repair
from .reports import create_report_dir
from .review_graph import build_review_graph


REPAIR_ATTEMPTS_PER_CANDIDATE = 2


def _current_pr(repo: Path, expected: dict, head_sha: str) -> tuple[GiteePullRequest, str]:
    number = expected.get("number")
    if type(number) is not int or number <= 0 or expected.get("head_sha") != head_sha:
        raise InputError("自动推送需要绑定原始版本的 Gitee PR 主图报告。")
    _, pr, intent = load_gitee_pr(str(repo), number)
    if pr["repository"].casefold() != str(expected.get("repository", "")).casefold() or any(
        pr[key] != expected.get(key) for key in ("head_sha", "target_sha", "target_ref", "merge_base_sha")
    ) or (expected.get("head_ref") is not None and pr["head_ref"] != expected["head_ref"]):
        raise InputError("Gitee PR 的仓库、分支或提交已变化，请先重新评审当前版本。")
    head_repo, head_ref = pr["head_repository"], pr["head_ref"]
    if (pr["state"] != "open" or not isinstance(head_repo, str) or head_repo.casefold() != pr["repository"].casefold()
            or not head_ref or head_ref == pr["target_ref"]):
        raise InputError("自动修复推送需要同仓库的开放 PR，并且源分支和目标分支必须不同。")
    run_git(repo, "check-ref-format", f"refs/heads/{head_ref}")
    return pr, intent
# _current_pr：核对 PR 的实时状态、来源和固定版本，防止修复过期的分支。


def _commit_patch(repo: Path, repair: dict, ref: str) -> str:
    head = repair["head_sha"]
    with TemporaryDirectory(prefix="pr-repair-") as temporary:
        workspace = Path(temporary) / "worktree"
        run_git(repo, "worktree", "add", "--detach", "--no-checkout", str(workspace), head)
        try:
            run_git(workspace, "read-tree", head)
            run_git(workspace, "apply", "--cached", "--whitespace=nowarn", "--", repair["report_paths"]["patch"])
            changed = decode_text(run_git(workspace, "diff", "--cached", "--name-status", "--no-renames", "-z", head))
            entries = changed.split("\0")[:-1]
            changes = sorted(zip(entries[::2], entries[1::2]))
            if changes != [("M", path) for path in sorted(repair["targets"])]:
                raise InputError("暂存的修改必须与补丁校验通过的已有源码文件完全一致。")
            tree = decode_text(run_git(workspace, "write-tree")).strip()
            commit = decode_text(run_git(
                workspace, "-c", "user.name=LangGraph Code Review", "-c", "user.email=code-review@example.invalid",
                "-c", "commit.gpgsign=false", "commit-tree", tree, "-p", head, "-m", f"Fix review finding {repair['finding_id']}",
            )).strip()
            run_git(repo, "update-ref", ref, commit, "")
            return commit
        finally:
            run_git(repo, "worktree", "remove", "--force", str(workspace))
# _commit_patch：在临时工作区的独立暂存区应用补丁，创建直接后继提交并保留本地引用。


def _push_context(original: dict, checks_profile: str | None, checks_config: CheckConfig | None,
                  security: bool, risk: tuple | None) -> tuple[GiteePullRequest, str, str, bool]:
    report_path = Path(original["source_report"])
    with report_path.open("rb") as stream:
        raw = stream.read(MAX_REPORT_BYTES + 1)
    if len(raw) > MAX_REPORT_BYTES or sha256(raw).hexdigest() != original["source_report_sha256"]:
        raise InputError("来源评审报告在修复期间发生变化或超过上限。")
    try:
        old = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise InputError("来源评审报告不是有效的 JSON。") from exc
    if not isinstance(old, dict) or old.get("report_kind") != "pipeline" or not isinstance(old.get("gitee_pr"), dict):
        raise InputError("自动推送需要 Gitee PR 评审主图生成的报告。")
    if checks_profile is None and checks_config is None:
        raise InputError("自动推送需要构建和测试配置。")
    if "check_gate" in old:
        old_config = old.get("checks_config")
        profile = "configured" if checks_config is not None else checks_profile
        if old.get("checks_profile") != profile or (checks_config is not None and (
            not isinstance(old_config, dict) or old_config.get("sha256") != checks_config._digest
        )):
            raise InputError("自动推送需要沿用原评审的构建和测试配置。")
    if (report_path.parent / APPROVAL_DB).is_file() and risk is None:
        raise InputError("来源报告启用了风险审批，请提供本轮的风险策略和作者。")
    repo = Path(original["repo"])
    pr, intent = _current_pr(repo, old["gitee_pr"], original["head_sha"])
    return pr, intent, gitee_push_url(repo, pr["repository"]), security or "security_gate" in old
# _push_context：核对原报告、PR 实时版本与必需检查配置。


def _write_audit(path: Path, audit: dict, status: str, **fields) -> dict:
    audit.update(status=status, **fields)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)
    return audit
# _write_audit：以原子替换保留补丁、复审与推送状态。


def _trial_review(original: dict, pr: GiteePullRequest, intent: str, head: str, client, directory: Path, *,
                  checks_profile: str | None, checks_config: CheckConfig | None, security: bool, approval: bool,
                  repair_loop: bool = False) -> tuple[dict, dict]:
    repaired_pr = {**pr, "head_sha": head}
    source = load_incremental_source(original["source_report"], original["repo"], head, security=security,
                                     checks=True, approval=approval, gitee_pr=repaired_pr)
    if source["source_report_sha256"] != original["source_report_sha256"]:
        raise InputError("复审使用的来源报告与生成补丁时不一致。")
    selected = f"{original['source_review_id']}/{original['finding_id']}"
    if not any(item["issue_id"] == selected for item in source["issues"]):
        raise InputError("所选候选已不在来源报告的待复审问题中。")
    if repair_loop:
        source["repair_loop"] = True
    graph = build_review_graph(client, directory, voting=True, checks_profile=checks_profile,
                               checks_config=checks_config, security=security, incremental_source=source, gitee_pr=repaired_pr)
    return source, graph.invoke({"repo": original["repo"], "base": pr["head_sha"], "head": head, "intent": intent})
# _trial_review：按原始人工报告复查累计补丁与所有旧候选，避免遗漏先前解决的问题。


def _review_summary(review: dict) -> dict:
    return {"review_id": review["review_id"], "report_paths": review["report_paths"],
            "review_gate": review["review_gate"], "checks": review["checks"],
            "issues": [{"issue_id": item["issue_id"], "outcome": item["outcome"]}
                       for item in review["incremental_review"]["issues"]]}
# _review_summary：在修复审计记录中保留复审结论与完整报告入口。


def _can_push(review: dict, source: dict, head: str) -> bool:
    gate, checks = review["review_gate"], review["check_gate"]
    return (gate["status"] == "passed" and gate["head_sha"] == head and not gate["blockers"]
            and checks["status"] == "passed" and checks["head_sha"] == head
            and {item["issue_id"] for item in review["incremental_review"]["issues"] if item["outcome"] == "resolved"}
            == {item["issue_id"] for item in source["issues"]})
# _can_push：仅放行同一提交上测试、复审和全部旧候选均通过的结果。


def _push_verified(repo: Path, pr: GiteePullRequest, intent: str, push_url: str, head: str, save) -> None:
    current, current_intent = _current_pr(repo, pr, pr["head_sha"])
    if current_intent != intent or gitee_push_url(repo, current["repository"]) != push_url:
        raise InputError("PR 修改目的或 Git 推送地址已变化，请重新运行评审。")
    remote_ref = f"refs/heads/{pr['head_ref']}"
    save("pushing")
    run_git(repo, "push", "--no-follow-tags", "--recurse-submodules=no",
            f"--force-with-lease={remote_ref}:{pr['head_sha']}", push_url, f"{head}:{remote_ref}")
# _push_verified：重新核对 PR，再用原始源提交作为租约推送最终提交。


def run_pr_repair(request: RepairState, client, directory: Path, *, checks_profile: str | None,
                  checks_config: CheckConfig | None, security: bool, risk: tuple | None = None) -> dict:
    original = request["request"]
    repo = Path(original["repo"])
    audit_path = directory / "pr-repair.json"
    audit = {**original, "status": "started", "report_paths": {"json": str(audit_path)}}

    def save(status: str, **fields) -> dict:
        return _write_audit(audit_path, audit, status, **fields)
    # save：保存单条修复的审计记录。

    try:
        pr, intent, push_url, security = _push_context(original, checks_profile, checks_config, security, risk)
        audit["gitee_pr"] = pr
        repair = run_repair(request, client, directory)
        audit["repair"] = repair
        if repair["status"] != "patch_ready":
            return save("patch_failed")

        ref = f"refs/code-review/repairs/{directory.name}"
        new_head = _commit_patch(repo, repair, ref)
        audit.update(repair_head_sha=new_head, local_ref=ref)
        review_dir = create_report_dir(directory)
        source, review = _trial_review(original, pr, intent, new_head, client, review_dir, checks_profile=checks_profile,
                                       checks_config=checks_config, security=security, approval=risk is not None)
        audit["review"] = _review_summary(review)
        if risk is not None:
            audit["approval"] = start_approval({**review, "changed_files": source["risk_changed_files"]}, review_dir, *risk)
        if not _can_push(review, source, new_head):
            return save("blocked")
        _push_verified(repo, pr, intent, push_url, new_head, save)
    except (InputError, OSError, sqlite3.Error) as exc:
        return save("push_unconfirmed" if audit["status"] == "pushing" else "failed", error=str(exc))
    return save("pushed")
# run_pr_repair：生成并提交 AI 补丁，复用主图验证同一修复提交，按固定源版本推送。


def _can_keep_progress(review: dict, remaining: set[str], trial_remaining: set[str]) -> bool:
    if not trial_remaining or not trial_remaining < remaining or review["checks"]["build"] != "passed":
        return False
    return all(
        item["source"] == "incremental_review"
        or (item["source"] == "automated_checks" and item.get("check") == "tests" and item["reason"] == "failed")
        for item in review["review_gate"]["blockers"]
    )
# _can_keep_progress：只接续确实减少旧问题的本地提交，允许尚存的旧问题继续阻塞测试。


def run_confirmed_repairs(snapshot: dict, human: dict, client, directory: Path, *, checks_profile: str | None,
                          checks_config: CheckConfig | None, security: bool, risk: tuple | None = None) -> dict:
    report_path = Path(human["report_paths"]["json"])
    review_id, head = human["review_id"], human["head_sha"]
    repo = Path(snapshot["repo"])
    choices = [item["finding_id"] for item in human["decision"]["decisions"]
               if item["action"] in {"confirm", "request_fix"} and item["finding_id"].startswith("F")]
    remaining = {item.get("issue_id") or f"{review_id}/{item['finding_id']}"
                 for item in human["review_gate"]["blockers"] if "issue_id" in item or "finding_id" in item}
    audit_path = directory / "pr-repair.json"
    audit = {"source_report": str(report_path), "source_review_id": review_id, "head_sha": head,
             "status": "started", "report_paths": {"json": str(audit_path)}, "attempts": []}

    def save(status: str, **fields) -> dict:
        return _write_audit(audit_path, audit, status, remaining_issues=sorted(remaining), **fields)
    # save：保存各次尝试和仍待处理的旧问题。

    try:
        if not remaining:
            return save("no_candidates" if human["review_gate"]["status"] == "passed" else "blocked",
                        review_gate=human["review_gate"])
        if not choices:
            return save("unresolved", reason="剩余问题没有已确认且可自动修复的普通候选。")
        with report_path.open("rb") as stream:
            raw = stream.read(MAX_REPORT_BYTES + 1)
        original = {"source_report": str(report_path), "source_review_id": review_id, "head_sha": head,
                    "repo": str(repo), "source_report_sha256": sha256(raw).hexdigest()}
        pr, intent, push_url, security = _push_context(original, checks_profile, checks_config, security, risk)
        audit["gitee_pr"] = pr
        attempts = Counter()
        feedback = {}
        while True:
            eligible = [item for item in choices if f"{review_id}/{item}" in remaining
                        and attempts[item] < REPAIR_ATTEMPTS_PER_CANDIDATE]
            if not eligible:
                return save("unresolved", reason="剩余问题超出自动修复范围，或已用完修复尝试次数。")
            finding_id = min(eligible, key=attempts.__getitem__)
            attempts[finding_id] += 1
            record = {"finding_id": finding_id, "base_sha": head, "status": "started"}
            audit["attempts"].append(record)
            save("running")
            try:
                request = load_repair_input(str(report_path), str(repo), finding_id, repair_head=head,
                                            feedback=feedback.get(finding_id))
            except InputError as exc:
                record.update(status="input_unavailable", error=str(exc))
                feedback[finding_id] = {"base_sha": head, "error": str(exc)}
                continue
            if request["request"]["source_report_sha256"] != original["source_report_sha256"]:
                raise InputError("来源评审报告在修复期间发生变化。")
            attempt_dir = create_report_dir(directory)
            repair = run_repair(request, client, attempt_dir)
            record["repair"] = repair
            if repair["status"] != "patch_ready":
                record["status"] = "patch_failed"
                feedback[finding_id] = {"base_sha": head, "error": repair.get("error", "补丁未通过校验。")}
                continue

            ref = f"refs/code-review/repairs/{attempt_dir.name}"
            trial_head = _commit_patch(repo, repair, ref)
            record.update(repair_head_sha=trial_head, local_ref=ref)
            review_dir = create_report_dir(attempt_dir)
            source, review = _trial_review({**original, "finding_id": finding_id}, pr, snapshot["intent"], trial_head, client,
                                           review_dir, checks_profile=checks_profile, checks_config=checks_config,
                                           security=security, approval=risk is not None, repair_loop=True)
            record["review"] = _review_summary(review)
            trial_remaining = {item["issue_id"] for item in review["incremental_review"]["issues"]
                               if item["outcome"] != "resolved"}
            if _can_push(review, source, trial_head):
                remaining = trial_remaining
                record["status"] = "passed"
                audit.update(repair_head_sha=trial_head, local_ref=ref, review=record["review"])
                if risk is not None:
                    audit["approval"] = start_approval({**review, "changed_files": source["risk_changed_files"]},
                                                       review_dir, *risk)
                _push_verified(repo, pr, intent, push_url, trial_head, save)
                return save("pushed")
            if _can_keep_progress(review, remaining, trial_remaining):
                remaining, head = trial_remaining, trial_head
                record["status"] = "progress"
                audit.update(local_head_sha=head, local_ref=ref)
                continue

            record["status"] = "blocked"
            feedback[finding_id] = {
                "base_sha": head,
                "blockers": review["review_gate"]["blockers"][:8],
                "issues": [{"issue_id": item["issue_id"], "reason": item["reason"][:500]}
                           for item in review["incremental_review"]["issues"] if item["outcome"] != "resolved"][:4],
                "checks": {name: item.get("output", "")[-1200:] for name, item in review["check_results"].items()
                           if item["status"] != "passed"},
            }
    except (InputError, OSError, sqlite3.Error) as exc:
        return save("push_unconfirmed" if audit["status"] == "pushing" else "failed", error=str(exc))
# run_confirmed_repairs：逐项尝试已确认候选，保留验证有进展的本地版本，最终只推送一次。
