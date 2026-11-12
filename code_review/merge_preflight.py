"""试合并 Gitee PR 的固定提交，并对组合版本执行构建和测试。"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

from .checks import CheckConfig, run_configured_checks, run_contract_checks
from .gitee_pr import GiteePullRequest, load_gitee_pr_snapshot
from .git_input import InputError, decode_text, run_git
from .platform_gate import gitee_ci_gate, gitee_platform_gate, gitee_risk_gate


def _merge_preview(repo: Path, pr: GiteePullRequest, run_id: str) -> dict:
    target, source = pr["target_sha"], pr["head_sha"]
    if pr["merge_base_sha"] == source:
        tree = decode_text(run_git(repo, "rev-parse", "--verify", f"{target}^{{tree}}")).strip()
        return {"status": "already_up_to_date", "commit_sha": target, "tree_sha": tree}

    with TemporaryDirectory(prefix="code-review-merge-") as temporary:
        root = Path(temporary)
        workspace, hooks = root / "worktree", root / "hooks"
        hooks.mkdir()
        no_hooks = ("-c", f"core.hooksPath={hooks}")
        identity = ("-c", "user.name=LangGraph Code Review", "-c", "user.email=code-review@example.invalid")
        run_git(repo, *no_hooks, "worktree", "add", "--detach", str(workspace), target)
        try:
            try:
                run_git(workspace, *no_hooks, *identity, "-c", "rerere.enabled=false", "-c", "merge.autostash=false",
                        "merge", "--no-commit", "--no-ff", "--no-edit", source)
            except InputError:
                conflicts = decode_text(run_git(workspace, "diff", "--name-only", "--diff-filter=U", "-z")).split("\0")[:-1]
                if conflicts:
                    return {"status": "conflict", "conflicting_files": conflicts}
                raise
            tree = decode_text(run_git(workspace, "write-tree")).strip()
            preview = decode_text(run_git(
                workspace, *identity, "-c", "commit.gpgsign=false", "commit-tree", tree,
                "-p", target, "-p", source, "-m", f"Merge preflight for Gitee PR #{pr['number']}",
            )).strip()
            ref = f"refs/code-review/merge-preflight/{run_id}"
            run_git(repo, "update-ref", ref, preview, "")
            return {"status": "merged", "commit_sha": preview, "tree_sha": tree, "local_ref": ref}
        finally:
            run_git(repo, "worktree", "remove", "--force", str(workspace))
# _merge_preview：在临时工作区试合并，保留冲突路径或可追溯的本地组合提交。


def _check_pr_version(repo: str, pr: GiteePullRequest) -> tuple[dict, dict | None]:
    try:
        _, latest, _, payload = load_gitee_pr_snapshot(repo, pr["number"])
    except InputError as exc:
        return {"status": "error", "error": str(exc)}, None
    if latest != pr:
        changed = {key: {"checked": pr[key], "current": latest[key]} for key in pr if latest[key] != pr[key]}
        return {"status": "changed", "changed": changed}, None
    return {"status": "current"}, payload
# _check_pr_version：在检查后重读 Gitee PR，识别期间变化的提交、分支或状态。


def run_merge_preflight(repo: str, pr: GiteePullRequest, directory: Path, *, config: CheckConfig | None = None,
                        required_ci: list[str] | None = None, risk_policy: dict | None = None,
                        author: object = None) -> dict:
    path = directory / "merge-preflight.json"
    result = {"review_id": directory.name, "report_kind": "merge_preflight", "repo": repo, "gitee_pr": pr,
              "checks": {"build": "not_run", "tests": "not_run"}, "version_check": {"status": "not_run"},
              "report_paths": {"json": str(path)}}
    blockers = []
    if pr["state"] != "open":
        preview = {"status": "not_run"}
        blockers.append({"source": "pull_request", "reason": "not_open"})
    else:
        try:
            preview = _merge_preview(Path(repo), pr, directory.name)
        except (InputError, OSError) as exc:
            preview = {"status": "error", "error": str(exc)}
        if preview["status"] in {"conflict", "error"}:
            blockers.append({"source": "merge_preview", "reason": preview["status"]})

    result["merge_preview"] = preview
    head = preview.get("commit_sha")
    if head is not None:
        state = {"repo": repo, "head_sha": head}
        result.update(run_contract_checks(state) if config is None else run_configured_checks(state, config=config))
        blockers.extend({"source": "automated_checks", **item} for item in result["check_gate"]["blockers"])
        if required_ci:
            result["gitee_ci"] = gitee_ci_gate(pr, required_ci)
            blockers.extend(result["gitee_ci"]["blockers"])
        if risk_policy is not None:
            result["risk_approval"] = gitee_risk_gate(repo, pr, head, risk_policy, author)
            blockers.extend(result["risk_approval"]["blockers"])
        version, platform = _check_pr_version(repo, pr)
        result["version_check"] = version
        if version["status"] != "current":
            blockers.append({"source": "pull_request_version", "reason": version["status"]})
        if platform is not None and (required_ci or risk_policy is not None):
            result["gitee_platform"] = gitee_platform_gate(platform)
            blockers.extend(result["gitee_platform"]["blockers"])

    status = "blocked" if blockers else "passed"
    result["status"] = status
    result["merge_gate"] = {"status": status, "source_sha": pr["head_sha"], "target_sha": pr["target_sha"],
                            "preview_sha": head, "blockers": blockers}
    with path.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
    return result
# run_merge_preflight：检查组合提交并记录合并、构建、测试及版本门禁证据。
