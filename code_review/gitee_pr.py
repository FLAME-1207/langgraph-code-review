"""将 Gitee PR 固定为本地评审使用的 Git 提交。"""

from http.client import HTTPException
import json
import os
from pathlib import Path
import re
from typing import TypedDict
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from .git_input import InputError, decode_text, resolve_commit, resolve_repository, run_git


ORIGIN_PATTERN = re.compile(
    r"(?:https://gitee\.com/|git@gitee\.com:|ssh://git@gitee\.com/)([\w.-]+)/([\w.-]+?)(?:\.git)?/?",
    re.IGNORECASE | re.ASCII,
)
SHA_PATTERN = re.compile(r"[0-9a-f]{40}")
MAX_PR_RESPONSE_BYTES = 512 * 1024


class GiteePullRequest(TypedDict):
    repository: str
    number: int
    url: str
    target_ref: str
    target_sha: str
    head_sha: str
    merge_base_sha: str


def _read_pr(repository: str, number: int) -> dict:
    """读取固定 Gitee API 的 PR 详情，错误中只保留状态信息。"""
    url = f"https://gitee.com/api/v5/repos/{repository}/pulls/{number}"
    request = Request(url, headers={"Accept": "application/json", "User-Agent": "langgraph-code-review"})
    token = os.environ.get("GITEE_TOKEN", "").strip()
    if token:
        request.add_unredirected_header("Authorization", f"token {token}")
    try:
        with urlopen(request, timeout=15) as response:
            response_url = response.geturl()
            raw = response.read(MAX_PR_RESPONSE_BYTES + 1)
    except HTTPError as exc:
        raise InputError(f"Gitee PR API 返回 HTTP {exc.code}，请检查 PR 编号和访问权限。") from None
    except (OSError, HTTPException, ValueError):
        raise InputError("Gitee PR 请求失败，请检查网络及 GITEE_TOKEN 配置。") from None
    if response_url != url:
        raise InputError("Gitee PR API 返回了重定向，请检查 origin 仓库地址。")
    if len(raw) > MAX_PR_RESPONSE_BYTES:
        raise InputError("Gitee PR 响应超过 512 KiB。")
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise InputError("Gitee PR 响应不是有效的 JSON。") from exc
    if not isinstance(payload, dict) or type(payload.get("number")) is not int or payload["number"] != number:
        raise InputError("Gitee 返回的 PR 编号与请求不一致。")
    return payload
# _read_pr：从 Gitee 读取 PR 元数据，限制响应大小并避免在报告中保存令牌。


def _load_commits(repo: Path, number: int, target_ref: str, target_sha: str, head_sha: str) -> None:
    """必要时获取 PR 和目标分支的对象，再验证 API 返回的原始哈希。"""
    ref = f"refs/heads/{target_ref}"
    run_git(repo, "check-ref-format", ref)
    try:
        commits = (resolve_commit(repo, target_sha), resolve_commit(repo, head_sha))
    except InputError:
        run_git(repo, "fetch", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head", "--refmap=",
                "origin", ref, f"refs/pull/{number}/head")
        try:
            commits = (resolve_commit(repo, target_sha), resolve_commit(repo, head_sha))
        except InputError:
            raise InputError("本地缺少 Gitee 返回的固定提交，请确认仓库历史完整后重新读取 PR。") from None
    if commits != (target_sha, head_sha):
        raise InputError("Gitee 返回的版本未指向相应的 Git 提交。")
# _load_commits：补齐本地 Git 对象，评审始终使用接口返回的提交哈希。


def load_gitee_pr(repo_path: str, number: int, intent: str | None = None) -> tuple[str, GiteePullRequest, str]:
    """从 origin 确定 PR 所属仓库，返回 PR 快照和作者意图。"""
    if type(number) is not int or number <= 0:
        raise InputError("Gitee PR 编号必须为正整数。")
    repo = resolve_repository(repo_path)
    origin = decode_text(run_git(repo, "config", "--get", "remote.origin.url")).strip()
    match = ORIGIN_PATTERN.fullmatch(origin)
    if match is None or any(part in {".", ".."} for part in match.groups()):
        raise InputError("--gitee-pr 需要指向 Gitee 仓库的 origin 地址。")
    repository = "/".join(match.groups())
    payload = _read_pr(repository, number)
    try:
        base, head = payload["base"], payload["head"]
        target_ref, target_sha, head_sha = base["ref"], base["sha"], head["sha"]
        target_repo = base["repo"]["full_name"]
    except (KeyError, TypeError) as exc:
        raise InputError("Gitee PR 响应缺少目标仓库、分支或提交字段。") from exc
    if not isinstance(target_repo, str) or target_repo.casefold() != repository.casefold():
        raise InputError("Gitee PR 的目标仓库与本地 origin 不一致。")
    if not isinstance(target_ref, str) or not target_ref:
        raise InputError("Gitee PR 缺少目标分支名。")
    if any(not isinstance(sha, str) or SHA_PATTERN.fullmatch(sha) is None for sha in (target_sha, head_sha)):
        raise InputError("Gitee PR 必须提供完整的提交哈希。")
    description = next((value.strip() for value in (intent, payload.get("body"), payload.get("title"))
                        if isinstance(value, str) and value.strip()), "")
    if not description:
        raise InputError("Gitee PR 缺少修改目的，请填写 PR 描述或传入 --intent。")
    _load_commits(repo, number, target_ref, target_sha, head_sha)
    bases = run_git(repo, "merge-base", "--all", target_sha, head_sha, allow_no_matches=True).splitlines()
    if len(bases) != 1:
        raise InputError("无法确定 PR 的唯一共同祖先，请检查仓库历史。")
    pr: GiteePullRequest = {
        "repository": repository, "number": number, "url": f"https://gitee.com/{repository}/pulls/{number}",
        "target_ref": target_ref, "target_sha": target_sha, "head_sha": head_sha,
        "merge_base_sha": decode_text(bases[0]),
    }
    return str(repo), pr, description
# load_gitee_pr：将 Gitee PR 的提交、共同祖先和作者意图转换为现有评审入口的输入。
