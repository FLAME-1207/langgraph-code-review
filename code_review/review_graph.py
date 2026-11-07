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
from .tool_loop import (MAX_MODEL_CALLS, REQUIRED_CALLER_SEARCH, TOOL_INSTRUCTIONS, TOOL_PROMPT_VERSION,
                        TOOL_SCHEMAS, aggregate_usage, assistant_message, check_request_budget,
                        execute_calls, requires_caller_search)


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
    model_elapsed_seconds: float | None
    model_attempts: int
    candidate_findings: list[Any] | None
    findings: list[dict]
    validation_errors: list[dict]
    validation_status: str
    errors: list[str]
    checks: dict
    report_paths: dict
    conversation: list[dict]
    tool_calls: list[dict]
    tool_trace: list[dict]
    context_gaps: list[str]
    tool_attempts: int
    model_history: list[dict]
    tool_schemas: list[dict]


def build_review_graph(client, report_dir: Path, with_tools: bool = False):
    """构建单路图，允许离线测试注入客户端，线上由命令行显式提供真实客户端。"""
    def prepare(state: LiveState) -> dict:
        """准备固定版本材料及本轮独立结果字段。"""
        return {
            **prepare_node(state), "review_id": report_dir.name,
            "started_at": datetime.now(timezone.utc).isoformat(), "prompt_version": TOOL_PROMPT_VERSION if with_tools else PROMPT_VERSION,
            "model_messages": [], "raw_response": "", "finish_reason": None,
            "candidate_findings": None, "findings": [], "validation_errors": [],
            "validation_status": "not_run", "errors": [], "usage": None,
            "requested_model": client.model_name, "model_attempts": 0,
            "checks": {"build": "not_run", "tests": "not_run", "independent_review": "not_run"},
            "conversation": [], "tool_calls": [], "tool_trace": [], "context_gaps": [],
            "tool_attempts": 0, "model_history": [],
            "tool_schemas": TOOL_SCHEMAS if with_tools else [],
        }
    # prepare：准备版本证据并初始化评审记录，不清空旧运行目录中的结果。

    def review(state: LiveState) -> dict:
        """组装提示词并调用一次模型，调用失败时保留可报告的失败状态。"""
        tool_choice = None
        try:
            if with_tools and state["model_attempts"] >= MAX_MODEL_CALLS:
                return {"status": "incomplete", "errors": ["模型调用预算耗尽，尚未获得最终候选。"]}
            messages = state["conversation"] if with_tools and state["conversation"] else build_messages(state)
            if with_tools:
                if not state["conversation"]:
                    messages[0]["content"] += TOOL_INSTRUCTIONS
                    if requires_caller_search(state["source_context"]):
                        tool_choice = "search_code"
                        messages[0]["content"] += REQUIRED_CALLER_SEARCH
                check_request_budget(messages)
        except InputError as exc:
            return {"status": "incomplete" if with_tools else "failed", "errors": [str(exc)]}
        try:
            result = (client.complete(messages, tools=TOOL_SCHEMAS, tool_choice=tool_choice)
                      if with_tools else client.complete(messages))
        except ModelCallError as exc:
            return {"model_messages": messages, "model_attempts": state["model_attempts"] + 1,
                    "usage": None, "model_elapsed_seconds": None, "status": "failed", "errors": [str(exc)]}
        update = {**result, "model_messages": messages, "model_attempts": state["model_attempts"] + 1, "status": "reviewed"}
        if with_tools:
            history = [*state["model_history"], {**result, "tool_choice": tool_choice}]
            update.update(model_history=history, usage=aggregate_usage(history), prompt_version=TOOL_PROMPT_VERSION,
                          model_elapsed_seconds=round(sum(item["model_elapsed_seconds"] for item in history), 3))
            try:
                message = assistant_message(result)
            except InputError as exc:
                return {**update, "status": "failed", "errors": [str(exc)]}
            update["conversation"] = [*messages, message]
            if tool_choice and not any(
                call["name"] == tool_choice and call["args"].get("version", "head") == "head"
                for call in result["tool_calls"]
            ):
                gap = "首轮缺少对 head 的必需调用点搜索。"
                return {**update, "status": "incomplete", "context_gaps": [gap]}
            if result["tool_calls"]:
                if result["finish_reason"] != "tool_calls":
                    update.update(status="failed", errors=["工具请求与结束原因不一致。"])
                elif update["model_attempts"] >= MAX_MODEL_CALLS:
                    update.update(status="incomplete", errors=["模型调用预算耗尽，工具请求未执行。"])
                else:
                    update["status"] = "needs_tools"
        return update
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
        final_status = status[result["validation_status"]]
        if with_tools and state["context_gaps"] and final_status == "completed":
            final_status = "incomplete"
        return {**result, "status": final_status}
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
        if state["status"] == "needs_tools":
            return "tools"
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
    routes = {"validate": "validate_findings", "report": "write_report"}
    if with_tools:
        builder.add_node("repository_tools", execute_calls)
        routes["tools"] = "repository_tools"
        builder.add_conditional_edges("repository_tools", after_tools, {"review": "review_change", "report": "write_report"})
    builder.add_conditional_edges("review_change", after_review, routes)
    builder.add_edge("validate_findings", "write_report")
    builder.add_edge("write_report", END)
    return builder.compile()
# build_review_graph：编译包含真实审查、校验和报告的图，保留原材料图作为独立入口。


def after_tools(state: LiveState) -> str:
    """工具完成后返回模型，预算等原因停止时直接报告。"""
    return "review" if state["status"] == "tools_done" else "report"
# after_tools：根据工具执行状态决定继续审查或保存不完整结果。
