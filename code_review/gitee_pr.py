"""将 Gitee PR 固定为本地评审使用的 Git 提交。"""

from http.client import HTTPException
import json
import os
from pathlib import Path
import re
from typing import TypedDict
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .git_input import InputError, decode_text, resolve_commit, resolve_repository, run_git


ORIGIN_PATTERN = re.compile(
    r"(?:https://gitee\.com/|git@gitee\.com:|ssh://git@gitee\.com/)([\w.-]+)/([\w.-]+?)(?:\.git)?/?",
    re.IGNORECASE | re.ASCII,
)
SHA_PATTERN = re.compile(r"[0-9a-f]{40}")
MAX_PR_RESPONSE_BYTES = 512 * 1024
PAGE_SIZE = 100
MAX_API_PAGES = 10


class GiteePullRequest(TypedDict):
    repository: str
    number: int
    url: str
    target_ref: str
    target_sha: str
    head_sha: str
    merge_base_sha: str
    state: str | None
    head_repository: str | None
    head_ref: str | None


def _request_pr_api(path: str, comment: str | None = None, *, response_type: type = dict,
                    check_run: dict | None = None, merge: bool = False) -> dict | list:
    """访问固定 Gitee PR API，错误中只保留状态信息。"""
    url = f"https://gitee.com/api/v5/repos/{path}"
    token = os.environ.get("GITEE_TOKEN", "").strip()
    headers = {"Accept": "application/json", "User-Agent": "langgraph-code-review"}
    data = None
    if comment is not None or check_run is not None:
        if not token:
            raise InputError("写入 Gitee API 需要 GITEE_TOKEN。")
        fields = check_run if check_run is not None else {"body": comment}
        headers["Content-Type"] = "application/json"
        data = json.dumps({**fields, "access_token": token}, ensure_ascii=False).encode("utf-8")
    if merge:
        if not token:
            raise InputError("合并 Gitee PR 需要 GITEE_TOKEN。")
        headers["Content-Type"] = "application/json"
        data = b'{"merge_method":"merge","prune_source_branch":false,"close_related_issue":false}'
    request = Request(url, data=data, headers=headers, method="PUT" if merge else None)
    if token and (data is None or merge):
        request.add_unredirected_header("Authorization", f"token {token}")
    try:
        with urlopen(request, timeout=15) as response:
            response_url = response.geturl()
            raw = response.read(MAX_PR_RESPONSE_BYTES + 1)
    except HTTPError as exc:
        hint = "请检查仓库权限和令牌授权。" if check_run is not None or merge else "请检查 PR 编号和访问权限。"
        raise InputError(f"Gitee PR API 返回 HTTP {exc.code}，{hint}") from None
    except (OSError, HTTPException, ValueError):
        raise InputError("Gitee PR 请求失败，请检查网络及 GITEE_TOKEN 配置。") from None
    if response_url != url:
        raise InputError("Gitee PR API 返回了重定向，请检查 origin 仓库地址。")
    if len(raw) > MAX_PR_RESPONSE_BYTES:
        raise InputError("Gitee PR 响应超过 512 KiB。")
    if merge:
        # 合并结果由后续独立读取的 PR 状态和 Git 提交确认。
        return {}
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise InputError("Gitee PR 响应不是有效的 JSON。") from exc
    if not isinstance(payload, response_type):
        raise InputError("Gitee PR API 返回的响应结构无效。")
    return payload
# _request_pr_api：读写 Gitee API，限制响应大小并避免在报告中保存令牌。


def _read_pr(repository: str, number: int) -> dict:
    payload = _request_pr_api(f"{repository}/pulls/{number}")
    if type(payload.get("number")) is not int or payload["number"] != number:
        raise InputError("Gitee 返回的 PR 编号与请求不一致。")
    return payload
# _read_pr：从 Gitee 读取并校验指定编号的 PR 元数据。


def request_pr_merge(pr: GiteePullRequest) -> None:
    _request_pr_api(f"{pr['repository']}/pulls/{pr['number']}/merge", merge=True)
# request_pr_merge：调用 Gitee 原生合并接口，保留源分支和关联 Issue 状态。


def _read_pages(path: str, *, check_name: str | None = None) -> list[dict]:
    records = {}
    expected_total = None
    for page in range(1, MAX_API_PAGES + 1):
        params = {"page": page, "per_page": PAGE_SIZE}
        if check_name is not None:
            query = urlencode({**params, "check_name": check_name, "filter": "all"})
            payload = _request_pr_api(f"{path}?{query}")
            items, total = payload.get("check_runs"), payload.get("total_count")
            if type(total) is not int or total < 0:
                raise InputError("Gitee 检查项响应缺少有效总数。")
            if expected_total is not None and total != expected_total:
                raise InputError("Gitee 检查项在分页期间有变化，请重试。")
            expected_total = total
        else:
            query = urlencode(params)
            items = _request_pr_api(f"{path}?{query}", response_type=list)
            total = None
        if not isinstance(items, list) or any(not isinstance(item, dict) or type(item.get("id")) is not int
                                              or item["id"] <= 0 for item in items):
            raise InputError("Gitee 分页记录的结构无效。")
        for item in items:
            if item["id"] in records:
                raise InputError("Gitee 分页期间记录有变化，请重试。")
            records[item["id"]] = item
        if total is not None:
            if len(records) == total:
                return list(records.values())
            if len(records) > total or not items:
                raise InputError("Gitee 检查项响应未覆盖完整结果。")
        elif len(items) < PAGE_SIZE:
            return list(records.values())
    raise InputError("Gitee 查询结果超过分页上限。")
# _read_pages：完整读取 Gitee 评论或检查项分页，拒绝不完整或重复的结果。


def list_pr_comments(pr: GiteePullRequest) -> list[dict]:
    return _read_pages(f"{pr['repository']}/pulls/{pr['number']}/comments")
# list_pr_comments：读取指定 PR 的评论及 Gitee 记录的发布账号。


def list_commit_check_runs(pr: GiteePullRequest, name: str) -> list[dict]:
    return _read_pages(f"{pr['repository']}/commits/{pr['head_sha']}/check-runs", check_name=name)
# list_commit_check_runs：查询固定源提交上指定名称的 Gitee 检查项。


def post_commit_check_run(pr: GiteePullRequest, name: str, conclusion: str, summary: str) -> int:
    payload = _request_pr_api(f"{pr['repository']}/check-runs", check_run={
        "name": name,
        "head_sha": pr["head_sha"],
        "status": "completed",
        "conclusion": conclusion,
        "output": {"title": name, "summary": summary},
    })
    check_id = payload.get("id")
    if type(check_id) is not int or check_id <= 0:
        raise InputError("Gitee 未返回有效的检查项编号，请按源提交查询发布结果。")
    return check_id
# post_commit_check_run：将已完成的检查发布到指定源提交并返回 Gitee 检查项编号。


def post_pr_comment(pr: GiteePullRequest, body: str) -> int:
    payload = _request_pr_api(f"{pr['repository']}/pulls/{pr['number']}/comments", body)
    comment_id = payload.get("id")
    if type(comment_id) is not int or comment_id <= 0:
        raise InputError("Gitee 未返回有效的评论编号，请在 PR 页面核对发布状态。")
    return comment_id
# post_pr_comment：向固定 PR 发布评审摘要并返回 Gitee 的评论编号。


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


def resolve_gitee_origin(repo_path: str) -> tuple[Path, str]:
    repo = resolve_repository(repo_path)
    origin = decode_text(run_git(repo, "config", "--get", "remote.origin.url")).strip()
    match = ORIGIN_PATTERN.fullmatch(origin)
    if match is None or any(part in {".", ".."} for part in match.groups()):
        raise InputError("--gitee-pr 需要指向 Gitee 仓库的 origin 地址。")
    return repo, "/".join(match.groups())
# resolve_gitee_origin：从本地 origin 解析固定的 Gitee 仓库身份。


def gitee_push_url(repo: Path, repository: str) -> str:
    urls = decode_text(run_git(repo, "config", "--get-all", "remote.origin.pushurl", allow_no_matches=True)).splitlines()
    if not urls:
        urls = decode_text(run_git(repo, "config", "--get-all", "remote.origin.url")).splitlines()
    match = ORIGIN_PATTERN.fullmatch(urls[0]) if len(urls) == 1 else None
    if match is None or "/".join(match.groups()).casefold() != repository.casefold():
        raise InputError("origin 必须有且只有一个指向当前 Gitee 仓库的推送地址。")
    return urls[0]
# gitee_push_url：核对 origin 的推送目的地，支持同一仓库的 HTTPS 或 SSH 地址。


def load_gitee_pr_snapshot(repo_path: str, number: int, intent: str | None = None) -> tuple[str, GiteePullRequest, str, dict]:
    """从 origin 确定 PR 所属仓库，返回 PR 快照和作者意图。"""
    if type(number) is not int or number <= 0:
        raise InputError("Gitee PR 编号必须为正整数。")
    repo, repository = resolve_gitee_origin(repo_path)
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
    head_repository = head.get("repo")
    head_ref = head.get("ref")
    pr: GiteePullRequest = {
        "repository": repository, "number": number, "url": f"https://gitee.com/{repository}/pulls/{number}",
        "target_ref": target_ref, "target_sha": target_sha, "head_sha": head_sha,
        "merge_base_sha": decode_text(bases[0]), "state": payload.get("state"),
        "head_repository": head_repository.get("full_name") if isinstance(head_repository, dict) else None,
        "head_ref": head_ref if isinstance(head_ref, str) and head_ref else None,
    }
    return str(repo), pr, description, payload
# load_gitee_pr_snapshot：返回固定版本、修改目的及同一次读取的原始平台数据。


def load_gitee_pr(repo_path: str, number: int, intent: str | None = None) -> tuple[str, GiteePullRequest, str]:
    repo, pr, description, _ = load_gitee_pr_snapshot(repo_path, number, intent)
    return repo, pr, description
# load_gitee_pr：将 Gitee PR 的提交、共同祖先和作者意图转换为现有评审入口的输入。
