"""完整单路审查图；模型客户端和输出目录作为运行依赖捕获，不进入 State。"""

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from langgraph.graph import END, START, StateGraph

from .findings import validate_response
from .git_input import InputError
from .graph import ReviewRequest, ReviewState, context_node, prepare_node
from .model import ModelCallError
from .prompts import PROMPT_VERSION, build_messages
from .reports import write_reports


class LiveState(ReviewState, total=False):
    review_id: str
    started_at: str
    finished_at: str
    prompt_version: str
    model_messages: list[dict]
    raw_response: str
    finish_reason: str | None
    model: str
    requested_model: str
    usage: dict | None
    model_elapsed_seconds: float
    model_attempts: int
    candidate_findings: list[Any] | None
    findings: list[dict]
    validation_errors: list[dict]
    validation_status: str
    errors: list[str]
    checks: dict
    report_paths: dict


def build_review_graph(client, report_dir: Path):
    """构建单路图，允许离线测试注入客户端，线上由命令行显式提供真实客户端。"""
    def prepare(state: LiveState) -> dict:
        """准备固定版本材料及本轮独立结果字段。"""
        return {
            **prepare_node(state), "review_id": report_dir.name,
            "started_at": datetime.now(timezone.utc).isoformat(), "prompt_version": PROMPT_VERSION,
            "model_messages": [], "raw_response": "", "finish_reason": None,
            "candidate_findings": None, "findings": [], "validation_errors": [],
            "validation_status": "not_run", "errors": [], "usage": None,
            "requested_model": client.model_name, "model_attempts": 0,
            "checks": {"build": "not_run", "tests": "not_run", "independent_review": "not_run"},
        }
    # prepare：准备版本证据并初始化评审记录，不清空旧运行目录中的结果。

    def review(state: LiveState) -> dict:
        """组装提示词并调用一次模型，调用失败时保留可报告的失败状态。"""
        try:
            messages = build_messages(state)
        except InputError as exc:
            return {"status": "failed", "errors": [str(exc)]}
        try:
            result = client.complete(messages)
        except ModelCallError as exc:
            return {"model_messages": messages, "model_attempts": 1, "status": "failed", "errors": [str(exc)]}
        return {**result, "model_messages": messages, "model_attempts": 1, "status": "reviewed"}
    # review：检查提示词预算再调用模型，无自动重试，失败记录不会伪装成成功。

    def validate(state: LiveState) -> dict:
        """检查完整终止和候选定位，再映射为流程状态。"""
        result = validate_response(state["raw_response"], state)
        if state["finish_reason"] != "stop":
            return {
                **result, "status": "failed", "validation_status": "invalid_output",
                "errors": [f"模型未完整正常终止：{state['finish_reason']}"],
            }
        status = {"validated": "completed", "incomplete": "incomplete", "invalid_output": "failed"}
        return {**result, "status": status[result["validation_status"]]}
    # validate：只有正常终止且程序校验通过才标记流程完成，候选仍未语义复核。

    def report(state: LiveState) -> dict:
        """无差异、失败和正常结果都生成可追溯的本地报告。"""
        finished = datetime.now(timezone.utc).isoformat()
        return {"finished_at": finished, "report_paths": write_reports({**state, "finished_at": finished}, report_dir)}
    # report：将证据、原始响应、候选和错误保存为 JSON 与 Markdown。

    def after_prepare(state: LiveState) -> str:
        """无差异直接报告，有变更才进入材料收集。"""
        return "collect" if state["changed_files"] else "report"
    # after_prepare：跳过空差异的模型请求。

    def after_review(state: LiveState) -> str:
        """模型调用成功后校验，调用失败直接保存失败记录。"""
        return "validate" if state["status"] == "reviewed" else "report"
    # after_review：区分有模型正文可校验与调用阶段已失败的路径。

    builder = StateGraph(LiveState, input_schema=ReviewRequest)
    builder.add_node("prepare_review", prepare)
    builder.add_node("collect_context", context_node)
    builder.add_node("review_change", review)
    builder.add_node("validate_findings", validate)
    builder.add_node("write_report", report)
    builder.add_edge(START, "prepare_review")
    builder.add_conditional_edges("prepare_review", after_prepare, {"collect": "collect_context", "report": "write_report"})
    builder.add_edge("collect_context", "review_change")
    builder.add_conditional_edges("review_change", after_review, {"validate": "validate_findings", "report": "write_report"})
    builder.add_edge("validate_findings", "write_report")
    builder.add_edge("write_report", END)
    return builder.compile()
# build_review_graph：编译包含真实审查、校验和报告的图，保留原材料图作为独立入口。
