"""在版本评审及合并预检通过后执行 Gitee PR 合并。"""

from hashlib import sha256
import json
from pathlib import Path

from .findings import reject_constant, unique_object
from .gitee_pr import GiteePullRequest, _read_pr, request_pr_merge
from .git_input import InputError, decode_text, run_git


MAX_REVIEW_BYTES = 8 * 1024 * 1024


def read_merge_review(path: str, pr: GiteePullRequest) -> dict:
    source = Path(path).expanduser().resolve()
    with source.open("rb") as stream:
        raw = stream.read(MAX_REVIEW_BYTES + 1)
    if len(raw) > MAX_REVIEW_BYTES:
        raise InputError("合并使用的评审报告超过 8 MiB。")
    try:
        review = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object, parse_constant=reject_constant)
    except (ValueError, RecursionError) as exc:
        raise InputError("合并使用的评审报告必须是有效的 UTF-8 JSON。") from exc
    if not isinstance(review, dict) or review.get("report_kind") != "pipeline":
        raise InputError("合并需要 LangGraph 主图生成的 review.json。")
    identity = ("number", "head_sha", "target_sha", "target_ref", "merge_base_sha", "head_ref")
    previous = review.get("gitee_pr")
    if (not isinstance(previous, dict) or not isinstance(previous.get("repository"), str)
            or previous["repository"].casefold() != pr["repository"].casefold()
            or type(previous.get("number")) is not int
            or any(previous.get(key) != pr[key] for key in identity)):
        raise InputError("评审报告必须对应当前 Gitee PR 的源提交、目标提交和分支。")
    gate = review.get("review_gate")
    if (review.get("status") not in {"completed", "no_changes"} or review.get("head_sha") != pr["head_sha"]
            or not isinstance(gate, dict) or gate.get("head_sha") != pr["head_sha"]
            or gate.get("status") != "passed" or gate.get("blockers") != []):
        raise InputError("合并需要当前源提交上无阻塞的评审报告。")
    return {"path": str(source), "sha256": sha256(raw).hexdigest(), "review_id": review.get("review_id"),
            "review_gate": gate}
# read_merge_review：核对主图报告与当前 PR 版本，记录通过证据和文件指纹。


def _verify_merge(repo: Path, pr: GiteePullRequest, preview: dict, run_id: str) -> dict:
    payload = _read_pr(pr["repository"], pr["number"])
    base, head = payload.get("base"), payload.get("head")
    if (payload.get("state") != "merged" or not isinstance(base, dict) or base.get("ref") != pr["target_ref"]
            or not isinstance(head, dict) or head.get("sha") != pr["head_sha"] or head.get("ref") != pr["head_ref"]):
        return {"status": "unconfirmed", "reason": "pr_state_or_version_mismatch", "pr_state": payload.get("state")}

    ref = f"refs/code-review/merges/{run_id}"
    run_git(repo, "fetch", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head", "--refmap=",
            "origin", f"refs/heads/{pr['target_ref']}:{ref}")
    commit, tree, parent_line = decode_text(run_git(repo, "show", "-s", "--format=%H%n%T%n%P", ref)).split("\n", 2)
    parents = parent_line.split()
    target, source = pr["target_sha"], pr["head_sha"]
    if preview["status"] == "already_up_to_date":
        expected_history = commit == target
    else:
        expected_history = parents == [target, source] or (commit == source and pr["merge_base_sha"] == target)
    matched = expected_history and tree == preview["tree_sha"]
    return {"status": "matched" if matched else "mismatch", "commit_sha": commit, "tree_sha": tree,
            "parents": parents, "local_ref": ref, "pr_state": payload["state"]}
# _verify_merge：读回 PR 和目标分支，核对实际合入的提交历史与测试过的文件树。


def execute_gitee_merge(preflight: dict, review: dict, directory: Path) -> dict:
    pr = preflight["gitee_pr"]
    path = directory / "gitee-merge.json"
    audit = {
        "review_id": directory.name, "report_kind": "gitee_merge", "gitee_pr": pr,
        "review_evidence": review, "merge_gate": preflight["merge_gate"],
        "preflight_report": preflight["report_paths"]["json"], "report_paths": {"json": str(path)},
    }

    def save(status: str) -> dict:
        audit["status"] = status
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(path)
        return audit
    # save：原子保存门禁、平台请求和合并验证状态。

    if preflight["status"] != "passed":
        return save("blocked")

    save("requesting")
    try:
        request_pr_merge(pr)
        audit["request"] = {"status": "accepted"}
    except InputError as exc:
        audit["request"] = {"status": "error", "error": str(exc)}
    save("verifying")
    try:
        audit["verification"] = _verify_merge(Path(preflight["repo"]), pr, preflight["merge_preview"], directory.name)
    except (InputError, OSError) as exc:
        audit["verification"] = {"status": "unconfirmed", "error": str(exc)}
    return save("merged" if audit["verification"]["status"] == "matched" else "merge_unconfirmed")
# execute_gitee_merge：通过门禁才请求合并，并把平台及 Git 读回结果落档。
