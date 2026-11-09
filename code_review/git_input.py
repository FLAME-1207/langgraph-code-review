"""第一步：冻结两个提交，读取它们的差异，不读取工作区源码。"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
from typing import TypedDict


MAX_OUTPUT_BYTES = 2 * 1024 * 1024


class InputError(ValueError):
    """用户输入、Git 读取或当前支持范围不满足要求。"""


class ReviewInput(TypedDict):
    repo: str
    intent: str
    base_sha: str
    head_sha: str
    changed_files: list[dict[str, str]]
    diff: str
    status: str


def run_git(repo: Path, *args: str, allow_no_matches: bool = False) -> bytes:
    """执行只读 Git 命令，限制等待时间，并拒绝超出范围的输出。"""
    env = os.environ.copy()
    # 防止父进程中的仓库覆盖配置使 --repo 指向另一个仓库。
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        env.pop(key, None)
    env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    try:
        result = subprocess.run(
            ["git", "--no-pager", "-C", str(repo), *args],
            capture_output=True, timeout=20, check=False, env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise InputError(f"无法读取 Git：{exc}") from exc
    if result.returncode and not (allow_no_matches and result.returncode == 1 and not result.stderr):
        message = result.stderr.decode("utf-8", errors="replace").strip()
        raise InputError(f"Git 命令失败：{message}")
    # 当前面向受控小仓库；这是读取后校验，不是流式内存上限。
    if len(result.stdout) > MAX_OUTPUT_BYTES:
        raise InputError("Git 输出超过 2 MiB；请缩小此次评审范围。")
    return result.stdout
# run_git: 执行只读 Git 命令，限制等待时间，并拒绝超出范围的输出。


def decode_text(data: bytes) -> str:
    """严格读取 UTF-8，避免替换乱码后悄悄丢失代码证据。"""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InputError("第一版只支持 UTF-8 文本及文件名。") from exc
# decode_text: 严格读取 UTF-8，避免替换乱码后悄悄丢失代码证据。


def resolve_commit(repo: Path, revision: str) -> str:
    """把分支、标签或提交名解析为固定的完整提交哈希。"""
    if not revision.strip():
        raise InputError("提交名不能为空。")
    return decode_text(run_git(
        repo, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}",
    )).strip()
# resolve_commit: 把分支、标签或提交名解析为固定的完整提交哈希。


def resolve_repository(repo: str | Path) -> Path:
    """校验目录并找到 Git 仓库根目录。"""
    repo_path = Path(repo).expanduser().resolve()
    if not repo_path.is_dir():
        raise InputError(f"仓库目录不存在：{repo_path}")
    root = decode_text(run_git(repo_path, "rev-parse", "--show-toplevel")).strip()
    return Path(root)
# resolve_repository：将用户指定的目录规范化为实际 Git 仓库根目录。


def prepare_review(repo: str | Path, base: str, head: str, intent: str) -> ReviewInput:
    """校验输入，比较两个提交的树，返回后续节点所需的任务材料。"""
    if not intent.strip():
        raise InputError("请提供此次修改的意图。")
    repo_path = resolve_repository(repo)
    base_sha = resolve_commit(repo_path, base)
    head_sha = resolve_commit(repo_path, head)
    common = ["--no-ext-diff", "--no-textconv", "--no-renames", "--ignore-submodules=none"]
    # -z 以 NUL 分隔，文件名中的空格、制表符等不会被误拆。
    names = decode_text(run_git(
        repo_path, "diff", *common, "--name-status", "-z", base_sha, head_sha, "--",
    )).split("\0")
    changed_files = []
    for index in range(0, len(names) - 1, 2):
        changed_files.append({"status": names[index], "path": names[index + 1]})
    if len(changed_files) > 20:
        raise InputError("第一版最多读取 20 个变更文件，请缩小范围。")
    diff = decode_text(run_git(
        repo_path, "diff", *common, "--no-color", "--no-relative", "--unified=3",
        base_sha, head_sha, "--",
    ))
    return {
        "repo": str(repo_path), "intent": intent.strip(),
        "base_sha": base_sha, "head_sha": head_sha,
        "changed_files": changed_files, "diff": diff,
        "status": "prepared" if changed_files else "no_changes",
    }
# prepare_review: 校验输入，比较两个提交的树，返回后续节点所需的任务材料。
