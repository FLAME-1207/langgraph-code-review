"""第二步：从固定提交读取文件和规则，补齐差异之外的审查材料。"""

from pathlib import Path
import re
from typing import TypedDict

from .git_input import InputError, ReviewInput, decode_text, run_git


MAX_FILE_BYTES = 96 * 1024
MAX_CONTEXT_BYTES = 512 * 1024
CPP_SUFFIXES = {".cpp", ".cc", ".cxx", ".h", ".hpp", ".hxx"}


class FileContext(TypedDict):
    path: str
    base_content: str | None
    head_content: str | None


class RuleContext(TypedDict):
    path: str
    commit_sha: str
    content: str


class ReviewContext(ReviewInput):
    source_context: list[FileContext]
    review_rules: RuleContext | None
    coverage: str


def read_committed_text(repo: Path, commit_sha: str, path: str) -> str | None:
    """读取提交中的普通 UTF-8 文件；不存在返回 None，不跟随链接或读取工作区。"""
    if re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit_sha) is None:
        raise InputError("上下文读取必须使用已经解析的完整提交哈希。")
    entry = run_git(
        repo, "--literal-pathspecs", "ls-tree", "--full-tree", "-l", "-z",
        commit_sha, "--", path,
    )
    if not entry:
        return None
    records = entry.rstrip(b"\0").split(b"\0")
    if len(records) != 1:
        raise InputError(f"文件定位不唯一：{path}")
    metadata, stored_path = records[0].split(b"\t", 1)
    if decode_text(stored_path) != path:
        raise InputError(f"文件定位不一致：{path}")
    mode, kind, object_id, size = metadata.split()
    if mode not in (b"100644", b"100755") or kind != b"blob":
        raise InputError(f"只支持普通文件，不支持链接、目录或子模块：{path}")
    if int(size) > MAX_FILE_BYTES:
        raise InputError(f"单文件超过 96 KiB，请缩小范围：{path}")
    raw = run_git(repo, "cat-file", "blob", object_id.decode("ascii"))
    if b"\0" in raw:
        raise InputError(f"不支持含 NUL 的二进制文件：{path}")
    return decode_text(raw)
# read_committed_text: 读取提交中的普通 UTF-8 文件；不存在返回 None，不跟随链接或读取工作区。


def collect_context(snapshot: ReviewInput) -> ReviewContext:
    """为输入快照补充变更文件的前后全文，以及 base 中的仓库级评审规则。"""
    result: ReviewContext = {
        **snapshot, "source_context": [], "review_rules": None,
        "coverage": "changed_files_only",
    }
    if not snapshot["changed_files"]:
        return result

    repo = Path(snapshot["repo"])
    base_sha, head_sha = snapshot["base_sha"], snapshot["head_sha"]
    rules = read_committed_text(repo, base_sha, "REVIEW.md")
    if rules is None:
        raise InputError("base 提交中缺少 REVIEW.md；请先提交仓库评审规则。")
    result["review_rules"] = {
        "path": "REVIEW.md", "commit_sha": base_sha, "content": rules,
    }
    context_bytes = len(rules.encode("utf-8"))
    for changed in snapshot["changed_files"]:
        path = changed["path"]
        if path != "REVIEW.md" and Path(path).suffix.lower() not in CPP_SUFFIXES:
            raise InputError(f"当前只支持 C++ 文件及根目录 REVIEW.md，未覆盖：{path}")
        before = read_committed_text(repo, base_sha, path)
        after = read_committed_text(repo, head_sha, path)
        if before is None and after is None:
            raise InputError(f"两个提交中均找不到变更文件：{path}")
        context_bytes += sum(len(text.encode("utf-8")) for text in (before, after) if text is not None)
        if context_bytes > MAX_CONTEXT_BYTES:
            raise InputError("源码与规则总量超过 512 KiB，请缩小范围。")
        result["source_context"].append({
            "path": path, "base_content": before, "head_content": after,
        })
    result["status"] = "context_ready"
    return result
# collect_context: 为输入快照补充变更文件的前后全文，以及 base 中的仓库级评审规则。
