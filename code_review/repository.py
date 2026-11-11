"""只读固定提交的搜索和代码读取；当前为离线工具，尚未绑定给模型。"""

import json
from pathlib import Path

from .context import CPP_SUFFIXES, read_committed_text
from .git_input import InputError, ReviewInput, decode_text, run_git


def validate_search_query(query: object) -> None:
    """校验固定提交字面搜索使用的单行查询。"""
    if not isinstance(query, str) or not query.strip() or len(query) > 160 or any(char in query for char in "\r\n\0"):
        raise InputError("query 必须是1至160字符的非空单行字符串。")
# validate_search_query：供搜索工具和补查计划共用查询校验，允许函数签名等源码片段。


def bounded_result(result: dict) -> dict:
    """拒绝过大的工具输出，避免单个超长代码行突破片段预算。"""
    if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) > 16 * 1024:
        raise InputError("工具输出超过16 KiB，请缩小读取范围或改用更具体的查询。")
    return result
# bounded_result：在返回工具数据前检查字节预算，超限明确失败而不静默截断。


class RepositoryReader:
    def __init__(self, snapshot: ReviewInput):
        """捕获已经解析的版本哈希，不随分支或工作区变化。"""
        self._repo = Path(snapshot["repo"])
        self._versions = {"base": snapshot["base_sha"], "head": snapshot["head_sha"]}
    # __init__：保存固定仓库与 base/head 哈希，供后续只读查询使用。

    def _commit(self, version: str) -> str:
        """只允许选择已冻结的 base/head，不接受新的任意版本名。"""
        if not isinstance(version, str) or version not in self._versions:
            raise InputError("version 只能选择 base 或 head。")
        return self._versions[version]
    # _commit：将允许的版本选项映射到固定提交。

    def _text(self, path: str, version: str) -> str:
        """验证仓库相对路径和支持类型，从提交中读取普通文件。"""
        if not isinstance(path, str) or "\0" in path:
            raise InputError("path 必须是合法字符串。")
        parts = path.split("/")
        if not path or "\\" in path or any(part in {"", ".", ".."} for part in parts) or ":" in path:
            raise InputError("path 必须是仓库相对路径，使用正斜杠且不能包含上级目录。")
        if path != "REVIEW.md" and Path(path).suffix.lower() not in CPP_SUFFIXES:
            raise InputError("当前检索只读取 C++ 文件及根目录 REVIEW.md。")
        content = read_committed_text(self._repo, self._commit(version), path)
        if content is None:
            raise InputError(f"所选提交中不存在文件：{path}")
        return content
    # _text：读取允许的仓库文件，不访问本机任意路径或跟随链接。

    def read_code(self, path: str, start_line: int = 1, end_line: int = 80, version: str = "head") -> dict:
        """读取最多120行，返回实际范围、总行数和版本来源。"""
        if type(start_line) is not int or type(end_line) is not int or not 1 <= start_line <= end_line:
            raise InputError("行号必须是正整数且起点不超过终点。")
        if end_line - start_line + 1 > 120:
            raise InputError("一次最多读取120行。")
        lines = self._text(path, version).splitlines()
        if start_line > len(lines) and lines:
            raise InputError("起始行超出文件范围。")
        end = min(end_line, len(lines))
        return bounded_result({
            "version": version, "commit_sha": self._commit(version), "path": path,
            "start_line": start_line if lines else 0, "end_line": end, "total_lines": len(lines),
            "lines": [{"line": index, "text": lines[index - 1]} for index in range(start_line, end + 1)],
        })
    # read_code：返回固定版本中指定代码范围及精确行号，供需要更多上下文时展开。

    def search_code(self, query: str, version: str = "head", max_hits: int = 5) -> dict:
        """文字搜索后返回匹配行及前后4行，明确命中和文件展开限制。"""
        validate_search_query(query)
        if type(max_hits) is not int or not 1 <= max_hits <= 8:
            raise InputError("max_hits 必须为1至8。")
        commit = self._commit(version)
        raw = run_git(self._repo, "grep", "-l", "-z", "-I", "-F", "-e", query, commit, "--", allow_no_matches=True)
        paths = [item.split(":", 1)[1] for item in decode_text(raw).split("\0") if item]
        paths = [path for path in paths if path == "REVIEW.md" or Path(path).suffix.lower() in CPP_SUFFIXES]
        result = {
            "query": query, "version": version, "commit_sha": commit, "hits": [], "skipped": [],
            "matching_files": len(paths), "truncated": len(paths) > 6,
        }
        # 每次最多展开6个匹配文件；返回给模型的是片段，而非所有全文。
        for path in paths[:6]:
            try:
                lines = self._text(path, version).splitlines()
            except InputError as exc:
                result["skipped"].append({"path": path, "reason": str(exc)})
                result["truncated"] = True
                continue
            for line, text in enumerate(lines, 1):
                if query not in text:
                    continue
                if len(result["hits"]) == max_hits:
                    result["truncated"] = True
                    return bounded_result(result)
                start, end = max(1, line - 4), min(len(lines), line + 4)
                result["hits"].append({
                    "path": path, "match_line": line, "start_line": start, "end_line": end,
                    "lines": [{"line": index, "text": lines[index - 1]} for index in range(start, end + 1)],
                })
        return bounded_result(result)
    # search_code：搜索固定提交并直接展示附近代码，供模型判断相关性，截断和跳过均显式记录。
