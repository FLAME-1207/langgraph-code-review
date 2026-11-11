"""从已保存的发现报告加载候选，逐条运行独立复核。"""

from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from .context import collect_context
from .findings import FIELDS, MAX_FINDINGS, candidate_errors, reject_constant, unique_object
from .git_input import InputError, prepare_review
from .model import ModelCallError
from .prompts import build_messages
from .reports import write_reports
from .tool_loop import TOOL_SCHEMAS, aggregate_usage, assistant_message, check_request_budget, execute_calls
from .verification_output import VERIFICATION_PROMPT, VERIFICATION_PROMPT_VERSION, validate_verdict


MAX_VERIFICATION_MODEL_CALLS = 8
MAX_VERIFICATION_TOOL_CALLS = 12
PER_CANDIDATE_MODEL_CALLS = 3
PER_CANDIDATE_TOOL_CALLS = 4


class VerificationRequest(TypedDict, total=False):
    source_report: str
    repo: str | None
    finding_ids: list[str] | None


class VerificationState(VerificationRequest, total=False):
    snapshot: dict
    source_report_sha256: str
    source_review_id: str
    candidates: list[dict]
    verifications: list[dict]
    started_at: str


def load_verification_input(state: VerificationRequest, *, include_source_verifications: bool = False) -> dict:
    """冻结报告内容，重新读取其提交对应的源码并校验待复核候选。"""
    path = Path(state["source_report"]).expanduser().resolve()
    with path.open("rb") as stream:
        raw = stream.read(8 * 1024 * 1024 + 1)
    if len(raw) > 8 * 1024 * 1024:
        raise InputError("发现报告超过 8 MiB。")
    try:
        report = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object, parse_constant=reject_constant)
    except (ValueError, RecursionError) as exc:
        raise InputError("发现报告不是有效的 UTF-8 JSON。") from exc
    if not isinstance(report, dict):
        raise InputError("发现报告必须是 JSON 对象。")
    for field in ("repo", "intent", "base_sha", "head_sha", "review_id"):
        if not isinstance(report.get(field), str) or not report[field].strip():
            raise InputError(f"发现报告缺少有效的 {field}。")
    for field in ("base_sha", "head_sha"):
        if re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", report[field]) is None:
            raise InputError("复核必须使用报告中冻结的完整提交哈希。")
    pipeline = report.get("report_kind") == "pipeline"
    field = "candidates" if pipeline else "findings"
    candidate_limit = 2 * MAX_FINDINGS if pipeline else MAX_FINDINGS
    candidates = report.get(field)
    if not isinstance(candidates, list) or len(candidates) > candidate_limit:
        raise InputError(f"报告的 {field} 必须为至多 {candidate_limit} 条的数组。")
    snapshot = collect_context(prepare_review(
        state.get("repo") or report["repo"], report["base_sha"], report["head_sha"], report["intent"],
    ))
    sources = {item["path"]: item["head_content"] for item in snapshot["source_context"]}
    ids = set()
    for finding in candidates:
        if not isinstance(finding, dict) or not FIELDS <= finding.keys():
            raise InputError("发现报告中存在不完整候选。")
        errors = candidate_errors({field: finding[field] for field in FIELDS}, sources)
        finding_id = finding.get("id")
        if errors:
            raise InputError("候选的位置或原文证据无效。")
        if (not isinstance(finding_id, str) or re.fullmatch(r"[A-Za-z0-9_-]{1,64}", finding_id) is None
                or finding_id in ids):
            raise InputError("候选的位置、原文证据或唯一 ID 无效。")
        origins = finding.get("sources", [])
        if not isinstance(origins, list) or any(
            not isinstance(origin, dict) or set(origin) != {"worker", "finding_id"}
            or any(not isinstance(value, str) or not value.strip() for value in origin.values())
            for origin in origins
        ):
            raise InputError("候选的发现分支来源无效。")
        ids.add(finding_id)
    selected = state.get("finding_ids")
    if selected and (len(set(selected)) != len(selected) or not set(selected) <= ids):
        raise InputError("所选候选 ID 重复或不在发现报告中。")
    result = {
        "source_report": str(path), "source_report_sha256": sha256(raw).hexdigest(),
        "source_review_id": report["review_id"], "snapshot": snapshot,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "candidates": [finding for finding in candidates if not selected or finding["id"] in selected],
        "verifications": [],
    }
    if include_source_verifications:
        result["source_verifications"] = report.get("verifications", [])
    return result
# load_verification_input：从原报告的固定提交重建材料，保留原候选 ID 与报告内容哈希。


def verify_candidate(context: dict, finding: dict, client, model_limit: int, tool_limit: int, *,
                     system_prompt: str = VERIFICATION_PROMPT) -> dict:
    """在独立对话和有限预算内查证一条候选。"""
    record = {
        "finding_id": finding["id"], "status": "incomplete", "verification_status": "uncertain",
        "reason": "本条候选尚未完成复核。", "evidence": [], "errors": [], "model_attempts": 0,
        "tool_attempts": 0, "tool_trace": [], "context_gaps": [], "conversation": [], "model_history": [],
    }
    try:
        if model_limit == 0:
            raise InputError("本轮复核模型请求预算已耗尽。")
        messages = build_messages(context, system_prompt=system_prompt)
        messages[0]["content"] += f"\n本条最多 {model_limit} 次模型请求、{tool_limit} 次工具调用。"
        material = json.loads(messages[1]["content"])
        material["candidate"] = {field: finding[field] for field in sorted(FIELDS)}
        messages[1]["content"] = json.dumps(material, ensure_ascii=False)
        record["conversation"] = messages
        for attempt in range(model_limit):
            check_request_budget(record["conversation"])
            entry = {"messages": record["conversation"]}
            record["model_history"].append(entry)
            record["model_attempts"] += 1
            entry.update(client.complete(record["conversation"], tools=TOOL_SCHEMAS))
            message = assistant_message(entry)
            record["conversation"] = [*record["conversation"], message]
            if entry["tool_calls"]:
                if entry["finish_reason"] != "tool_calls":
                    raise InputError("工具调用与结束原因不一致。")
                if attempt + 1 == model_limit:
                    raise InputError("本条复核模型预算耗尽，最后一批工具请求未执行。")
                lookup = execute_calls({**context, **record, "tool_calls": entry["tool_calls"]}, max_calls=tool_limit)
                if lookup["status"] != "tools_done":
                    raise InputError(lookup["errors"][0])
                record.update({key: lookup[key] for key in ("conversation", "tool_trace", "tool_attempts", "context_gaps")})
                continue
            if entry["finish_reason"] != "stop":
                raise InputError("复核响应未完整正常终止。")
            record["model_verdict"] = validate_verdict(entry["raw_response"], context, record["tool_trace"])
            if record["context_gaps"]:
                raise InputError("复核存在失败或截断的工具结果，关键证据可能不完整。")
            record.update(record["model_verdict"], status="completed")
            break
    except (InputError, ModelCallError) as exc:
        record.update(reason=str(exc), errors=[str(exc)])
    history = record["model_history"]
    elapsed = [item.get("model_elapsed_seconds") for item in history]
    record.update(
        usage=aggregate_usage(history) if history else None,
        model_elapsed_seconds=round(sum(elapsed), 3) if history and all(value is not None for value in elapsed) else None,
    )
    return record
# verify_candidate：建立新会话并查证候选，失败或预算不足保留 uncertain 与完整调用记录。


def build_verification_graph(client, report_dir: Path):
    """构建加载报告、逐条复核、汇总保存的有界图。"""
    def verify_next(state: VerificationState) -> dict:
        """将剩余总预算分配给下一条候选。"""
        records = state["verifications"]
        model_left = MAX_VERIFICATION_MODEL_CALLS - sum(item["model_attempts"] for item in records)
        tool_left = MAX_VERIFICATION_TOOL_CALLS - sum(item["tool_attempts"] for item in records)
        finding = state["candidates"][len(records)]
        if model_left == 0:
            skipped = [verify_candidate(state["snapshot"], candidate, client, 0, tool_left)
                       for candidate in state["candidates"][len(records):]]
            return {"verifications": [*records, *skipped]}
        result = verify_candidate(state["snapshot"], finding, client,
                                  min(PER_CANDIDATE_MODEL_CALLS, model_left), min(PER_CANDIDATE_TOOL_CALLS, tool_left))
        return {"verifications": [*records, result]}
    # verify_next：顺序复核下一条候选，消耗预算时计入所有已发请求与工具尝试。

    def route(state: VerificationState) -> str:
        """所有候选有结果后写报告，尚有候选则继续。"""
        return "verify" if len(state["verifications"]) < len(state["candidates"]) else "report"
    # route：保证每条候选都有确认、驳回或不确定记录。

    def report(state: VerificationState) -> dict:
        """汇总复核结论与成本，保存新的报告目录。"""
        records = state["verifications"]
        by_id = {item["finding_id"]: item for item in records}
        groups = {status: [] for status in ("confirmed", "rejected", "uncertain")}
        for finding in state["candidates"]:
            status = by_id[finding["id"]]["verification_status"]
            groups[status].append({**finding, "verification_status": status})
        completed = all(item["status"] == "completed" for item in records)
        history = [entry for item in records for entry in item["model_history"]]
        elapsed = [entry.get("model_elapsed_seconds") for entry in history]
        models = {entry["model"] for entry in history if "model" in entry}
        retrieved = any("error" not in call["result"] for item in records for call in item["tool_trace"])
        finished = datetime.now(timezone.utc).isoformat()
        payload = {
            **state["snapshot"], "review_id": report_dir.name, "report_kind": "verification",
            "source_report": state["source_report"], "source_report_sha256": state["source_report_sha256"],
            "source_review_id": state["source_review_id"], "prompt_version": VERIFICATION_PROMPT_VERSION,
            "started_at": state["started_at"], "finished_at": finished,
            "candidates": state["candidates"], "verifications": records,
            "status": ("completed" if completed else "incomplete") if records else "no_candidates",
            "validation_status": ("validated" if completed else "incomplete") if records else "not_run",
            "coverage": "changed_files_and_retrieved_context" if retrieved else state["snapshot"]["coverage"],
            "checks": {"build": "not_run", "tests": "not_run", "independent_review":
                       ("completed" if completed else "incomplete") if records else "not_run"},
            "findings": groups["confirmed"], "rejected_findings": groups["rejected"], "uncertain_findings": groups["uncertain"],
            "verification_summary": {status: len(items) for status, items in groups.items()},
            "requested_model": client.model_name, "model": next(iter(models)) if len(models) == 1 else None,
            "model_attempts": sum(item["model_attempts"] for item in records),
            "tool_attempts": sum(item["tool_attempts"] for item in records),
            "usage": aggregate_usage(history) if history else None,
            "model_elapsed_seconds": round(sum(elapsed), 3) if history and all(value is not None for value in elapsed) else None,
            "errors": [f"{item['finding_id']}：{error}" for item in records for error in item["errors"]],
            "validation_errors": [],
            "context_gaps": [f"{item['finding_id']}：{gap}" for item in records for gap in item["context_gaps"]],
        }
        payload["report_paths"] = write_reports(payload, report_dir)
        return {"snapshot": payload}
    # report：保留原候选、全部复核结论和固定版本证据，汇总确认问题及未决问题。

    builder = StateGraph(VerificationState, input_schema=VerificationRequest)
    builder.add_node("load_report", load_verification_input)
    builder.add_node("verify_candidate", verify_next)
    builder.add_node("write_report", report)
    builder.add_edge(START, "load_report")
    builder.add_conditional_edges("load_report", route, {"verify": "verify_candidate", "report": "write_report"})
    builder.add_conditional_edges("verify_candidate", route, {"verify": "verify_candidate", "report": "write_report"})
    builder.add_edge("write_report", END)
    return builder.compile()
# build_verification_graph：编译独立复核图，逐条处理候选并生成可追溯报告。
