"""校验候选的格式和定位；不判断缺陷推理是否成立。"""

from copy import deepcopy
import json
from typing import Any, Literal, TypedDict

from .context import ReviewContext


MAX_RESPONSE_BYTES = 256 * 1024
MAX_FINDINGS = 50
TEXT_FIELDS = {"title", "path", "severity", "origin", "trigger", "impact", "evidence", "suggested_fix"}
FIELDS = TEXT_FIELDS | {"start_line", "end_line"}


class CandidateFinding(TypedDict):
    title: str
    path: str
    start_line: int
    end_line: int
    severity: Literal["high", "medium", "low"]
    origin: Literal["introduced", "pre_existing", "uncertain"]
    trigger: str
    impact: str
    evidence: str
    suggested_fix: str


class CheckedFinding(CandidateFinding):
    id: str
    verification_status: Literal["unverified"]


class ValidationError(TypedDict):
    candidate_index: int | None
    message: str


class ValidationResult(TypedDict):
    raw_response: str
    candidate_findings: list[Any] | None
    findings: list[CheckedFinding]
    validation_errors: list[ValidationError]
    validation_status: Literal["validated", "invalid_output", "incomplete"]


def unique_object(pairs: list[tuple[str, Any]]) -> dict:
    """拒绝重复 JSON 键，避免同一字段的前后值被悄悄覆盖。"""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"JSON 键重复：{key}")
        result[key] = value
    return result
# unique_object：构建 JSON 对象并拒绝重复字段。


def reject_constant(value: str) -> None:
    """拒绝 NaN、Infinity 等非标准 JSON 常量。"""
    raise ValueError(f"非标准 JSON 常量：{value}")
# reject_constant：让非标准数值常量明确解析失败。


def candidate_errors(candidate: Any, head_sources: dict[str, str | None]) -> list[str]:
    """检查一条候选的字段、head 行号范围及源码证据。"""
    if not isinstance(candidate, dict):
        return ["候选必须是 JSON 对象。"]
    errors = []
    missing, extra = FIELDS - candidate.keys(), candidate.keys() - FIELDS
    if missing:
        errors.append(f"缺少字段：{', '.join(sorted(missing))}")
    if extra:
        errors.append(f"不支持的字段：{', '.join(sorted(extra))}")
    if missing or extra:
        return errors
    for field in sorted(TEXT_FIELDS):
        if not isinstance(candidate[field], str) or not candidate[field].strip():
            errors.append(f"{field} 必须是非空字符串。")
    # bool 在 Python 中是 int 的子类，行号必须显式拒绝 true/false。
    for field in ("start_line", "end_line"):
        if type(candidate[field]) is not int:
            errors.append(f"{field} 必须是整数，不能是布尔值或字符串。")
    if errors:
        return errors
    if candidate["severity"] not in {"high", "medium", "low"}:
        errors.append("severity 必须是 high/medium/low。")
    if candidate["origin"] not in {"introduced", "pre_existing", "uncertain"}:
        errors.append("origin 必须是 introduced/pre_existing/uncertain。")
    path = candidate["path"]
    if path not in head_sources:
        errors.append("path 不在本轮已收集的变更文件中。")
        return errors
    source = head_sources[path]
    if source is None:
        errors.append("文件已删除，首版不支持仅存在于 base 的定位。")
        return errors
    lines = source.splitlines()
    start, end = candidate["start_line"], candidate["end_line"]
    if not 1 <= start <= end <= len(lines):
        errors.append("行号必须位于 head 文件范围内，且 start_line <= end_line。")
        return errors
    evidence = candidate["evidence"].replace("\r\n", "\n")
    if evidence not in "\n".join(lines[start - 1:end]):
        errors.append("evidence 与指定 head 行号范围内的源码不匹配。")
    return errors
# candidate_errors：检查候选结构及 head 代码位置，返回所有可确定的格式或定位错误。


def validate_response(raw_response: str, context: ReviewContext) -> ValidationResult:
    """保留原始输出，解析并逐项校验候选，区分无问题与输出失败。"""
    result: ValidationResult = {
        "raw_response": raw_response, "candidate_findings": None,
        "findings": [], "validation_errors": [], "validation_status": "invalid_output",
    }
    try:
        if len(raw_response.encode("utf-8")) > MAX_RESPONSE_BYTES:
            raise ValueError("响应超过 256 KiB。")
        parsed = json.loads(raw_response, object_pairs_hook=unique_object, parse_constant=reject_constant)
        if not isinstance(parsed, dict) or set(parsed) != {"findings"}:
            raise ValueError("顶层必须是仅含 findings 的 JSON 对象。")
        if not isinstance(parsed["findings"], list):
            raise ValueError("findings 必须是数组。")
        # 在限制检查之前保留已解析候选，超限时不静默截断。
        result["candidate_findings"] = deepcopy(parsed["findings"])
        if len(parsed["findings"]) > MAX_FINDINGS:
            raise ValueError("单轮候选超过 50 条。")
    except (ValueError, RecursionError, UnicodeEncodeError) as exc:
        result["validation_errors"].append({"candidate_index": None, "message": str(exc)})
        return result

    changed = {item["path"] for item in context["changed_files"]}
    sources = {
        item["path"]: item["head_content"]
        for item in context["source_context"] if item["path"] in changed
    }
    for index, candidate in enumerate(parsed["findings"]):
        errors = candidate_errors(candidate, sources)
        if errors:
            result["validation_errors"].extend(
                {"candidate_index": index, "message": message} for message in errors
            )
        else:
            result["findings"].append({
                **deepcopy(candidate), "id": f"F{index + 1:04d}", "verification_status": "unverified",
            })
    result["validation_status"] = "incomplete" if result["validation_errors"] else "validated"
    return result
# validate_response：保留原始候选并生成校验结果，任何失败都不伪装成成功零问题。


def validate_model_result(state: dict) -> dict:
    """检查正常终止，将候选校验和覆盖缺口映射为流程状态。"""
    result = validate_response(state["raw_response"], state)
    if state["finish_reason"] != "stop":
        return {
            **result, "status": "failed", "validation_status": "invalid_output",
            "errors": [f"模型未完整正常终止：{state['finish_reason']}"],
        }
    statuses = {"validated": "completed", "incomplete": "incomplete", "invalid_output": "failed"}
    status = statuses[result["validation_status"]]
    if state.get("context_gaps") and status == "completed":
        status = "incomplete"
    return {**result, "status": status}
# validate_model_result：统一判定模型结束状态、候选校验和覆盖缺口。
