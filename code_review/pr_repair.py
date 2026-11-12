"""把 AI 补丁应用到固定 PR 提交，复审通过后推送源分支。"""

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
from .repair import RepairState, run_repair
from .reports import create_report_dir
from .review_graph import build_review_graph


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


def run_pr_repair(request: RepairState, client, directory: Path, *, checks_profile: str | None,
                  checks_config: CheckConfig | None, security: bool, risk: tuple | None = None) -> dict:
    original = request["request"]
    repo, report_path = Path(original["repo"]), Path(original["source_report"])
    audit_path = directory / "pr-repair.json"
    audit = {**original, "status": "started", "report_paths": {"json": str(audit_path)}}

    def save(status: str, **fields) -> dict:
        audit.update(status=status, **fields)
        temporary = audit_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(audit_path)
        return audit
    # save：以原子替换保存状态、补丁和复审记录的位置。

    try:
        with report_path.open("rb") as stream:
            raw = stream.read(MAX_REPORT_BYTES + 1)
        if len(raw) > MAX_REPORT_BYTES or sha256(raw).hexdigest() != original["source_report_sha256"]:
            raise InputError("来源评审报告在修复期间发生变化。")
        old = json.loads(raw)
        if old.get("report_kind") != "pipeline" or not isinstance(old.get("gitee_pr"), dict):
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
        pr, intent = _current_pr(repo, old["gitee_pr"], original["head_sha"])
        push_url = gitee_push_url(repo, pr["repository"])
        audit["gitee_pr"] = pr
        repair = run_repair(request, client, directory)
        audit["repair"] = repair
        if repair["status"] != "patch_ready":
            return save("patch_failed")

        ref = f"refs/code-review/repairs/{directory.name}"
        new_head = _commit_patch(repo, repair, ref)
        audit.update(repair_head_sha=new_head, local_ref=ref)
        repaired_pr = {**pr, "head_sha": new_head}
        security = security or "security_gate" in old
        source = load_incremental_source(str(report_path), str(repo), new_head, security=security, checks=True,
                                         approval=risk is not None, gitee_pr=repaired_pr)
        if source["source_report_sha256"] != original["source_report_sha256"]:
            raise InputError("复审使用的来源报告与生成补丁时不一致。")
        selected = f"{original['source_review_id']}/{original['finding_id']}"
        if not any(item["issue_id"] == selected for item in source["issues"]):
            raise InputError("所选候选已不在来源报告的待复审问题中。")
        review_dir = create_report_dir(directory)
        graph = build_review_graph(client, review_dir, voting=True, checks_profile=checks_profile,
                                   checks_config=checks_config, security=security, incremental_source=source, gitee_pr=repaired_pr)
        review = graph.invoke({"repo": str(repo), "base": pr["head_sha"], "head": new_head, "intent": intent})
        gate = review["review_gate"]
        issues = review["incremental_review"]["issues"]
        audit["review"] = {"review_id": review["review_id"], "report_paths": review["report_paths"], "review_gate": gate,
                           "checks": review["checks"], "issues": [{"issue_id": item["issue_id"], "outcome": item["outcome"]}
                                                                  for item in issues]}
        if risk is not None:
            audit["approval"] = start_approval({**review, "changed_files": source["risk_changed_files"]}, review_dir, *risk)
        if (gate["status"] != "passed" or gate["head_sha"] != new_head or gate["blockers"]
                or review["check_gate"]["head_sha"] != new_head or review["check_gate"]["status"] != "passed"
                or {item["issue_id"] for item in issues if item["outcome"] == "resolved"}
                != {item["issue_id"] for item in source["issues"]}):
            return save("blocked")

        current, current_intent = _current_pr(repo, pr, pr["head_sha"])
        if current_intent != intent or gitee_push_url(repo, current["repository"]) != push_url:
            raise InputError("PR 修改目的或 Git 推送地址已变化，请重新运行评审。")
        remote_ref = f"refs/heads/{pr['head_ref']}"
        save("pushing")
        run_git(repo, "push", "--no-follow-tags", "--recurse-submodules=no",
                f"--force-with-lease={remote_ref}:{pr['head_sha']}", push_url, f"{new_head}:{remote_ref}")
    except (InputError, OSError, sqlite3.Error) as exc:
        return save("push_unconfirmed" if audit["status"] == "pushing" else "failed", error=str(exc))
    return save("pushed")
# run_pr_repair：生成并提交 AI 补丁，复用主图验证同一修复提交，按固定源版本推送。
