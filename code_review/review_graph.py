"""单路与并行发现共用评审节点，父图负责收集材料和保存报告。"""

from datetime import datetime, timezone
from functools import partial
from operator import or_
from pathlib import Path
from typing import Annotated, Any

from langgraph.graph import END, START, StateGraph

from .checks import CHECK_PROFILES, CheckConfig, run_configured_checks, run_contract_checks
from .evidence_check import route_after_discovery, run_evidence_check
from .findings import validate_model_result
from .gate import evaluate_review_gate
from .gitee_pr import GiteePullRequest
from .git_input import InputError
from .graph import ReviewRequest, ReviewState, context_node, prepare_node
from .incremental import recheck_issues
from .model import ModelCallError
from .parallel import PARALLEL_PROMPT_VERSION, WORKER_FOCUS, WORKER_RESULT_FIELDS, merge_workers
from .prompts import PROMPT_VERSION, build_messages
from .reports import write_reports
from .security import (SECURITY_MODEL_CALLS, SECURITY_PROMPT, SECURITY_TOOL_CALLS, SECURITY_TOOL_INSTRUCTIONS,
                       SECURITY_VERIFICATION_PROMPT, run_security_review, vote_on_security_candidates)
from .tool_loop import (MAX_MODEL_CALLS, MAX_TOOL_CALLS, TOOL_INSTRUCTIONS, TOOL_PROMPT_VERSION, TOOL_SCHEMAS,
                        aggregate_usage, assistant_message, check_request_budget, execute_calls)
from .voting import apply_panel, build_voting_graph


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


class ParallelState(LiveState, total=False):
    workers: Annotated[dict[str, dict], or_]
    evidence_check: dict


class PipelineState(ParallelState, total=False):
    report_kind: str
    gitee_pr: GiteePullRequest
    candidates: list[dict]
    verifications: list[dict]
    discovery: dict
    voting: dict
    verification_summary: dict[str, int]
    rejected_findings: list[dict]
    uncertain_findings: list[dict]
    checks_profile: str
    checks_config: dict
    check_results: dict
    check_gate: dict
    security_review: dict
    security_gate: dict
    review_gate: dict
    incremental_review: dict


def _add_worker_nodes(builder: StateGraph, client, terminal: str, with_tools: bool, focus: str = "",
                      *, security: bool = False) -> None:
    """注册可在单路图或并行子图使用的模型、查阅和校验节点。"""
    budget_shares = len(WORKER_FOCUS) if focus else 1
    model_limit = SECURITY_MODEL_CALLS if security else MAX_MODEL_CALLS // budget_shares
    tool_limit = SECURITY_TOOL_CALLS if security else MAX_TOOL_CALLS // budget_shares
    instructions = SECURITY_TOOL_INSTRUCTIONS if security else TOOL_INSTRUCTIONS

    def review(state: LiveState) -> dict:
        """组装提示词并调用一次模型，调用失败时保留可报告的失败状态。"""
        try:
            if with_tools and state["model_attempts"] >= model_limit:
                return {"status": "incomplete", "errors": ["模型调用预算耗尽，尚未获得最终候选。"]}
            messages = state["conversation"] if with_tools else []
            if not messages:
                messages = build_messages(state, system_prompt=SECURITY_PROMPT) if security else build_messages(state)
            if with_tools:
                if not state["conversation"]:
                    messages[0]["content"] += instructions.format(model_calls=model_limit, tool_calls=tool_limit)
                    if focus:
                        messages[0]["content"] += f"\n本工作者的审查侧重点：{focus}"
                check_request_budget(messages)
        except InputError as exc:
            return {"status": "incomplete" if with_tools else "failed", "errors": [str(exc)]}
        try:
            result = client.complete(messages, tools=TOOL_SCHEMAS) if with_tools else client.complete(messages)
        except ModelCallError as exc:
            return {"model_messages": messages, "model_attempts": state["model_attempts"] + 1,
                    "usage": None, "model_elapsed_seconds": None, "status": "failed", "errors": [str(exc)]}
        update = {**result, "model_messages": messages, "model_attempts": state["model_attempts"] + 1, "status": "reviewed"}
        if with_tools:
            history = [*state["model_history"], result]
            update.update(model_history=history, usage=aggregate_usage(history),
                          model_elapsed_seconds=round(sum(item["model_elapsed_seconds"] for item in history), 3))
            try:
                message = assistant_message(result)
            except InputError as exc:
                return {**update, "status": "failed", "errors": [str(exc)]}
            update["conversation"] = [*messages, message]
            if result["tool_calls"]:
                if result["finish_reason"] != "tool_calls":
                    update.update(status="failed", errors=["工具请求与结束原因不一致。"])
                elif update["model_attempts"] >= model_limit:
                    update.update(status="incomplete", errors=["模型调用预算耗尽，工具请求未执行。"])
                else:
                    update["status"] = "needs_tools"
        return update
    # review：检查提示词预算再调用模型，无自动重试，失败记录不会伪装成成功。

    def after_review(state: LiveState) -> str:
        """模型调用成功后校验，调用失败时结束本分支。"""
        if state["status"] == "needs_tools":
            return "tools"
        return "validate" if state["status"] == "reviewed" else "done"
    # after_review：根据模型结果选择查阅、校验或结束分支。

    builder.add_node("review_change", review)
    builder.add_node("validate_findings", validate_model_result)
    routes = {"validate": "validate_findings", "done": terminal}
    if with_tools:
        builder.add_node("repository_tools", partial(execute_calls, max_calls=tool_limit))
        routes["tools"] = "repository_tools"
        builder.add_conditional_edges("repository_tools", after_tools, {"review": "review_change", "done": terminal})
    builder.add_conditional_edges("review_change", after_review, routes)
    builder.add_edge("validate_findings", terminal)
# _add_worker_nodes：复用单路审查流程，按当前工作者的份额限制模型和工具调用。


def _worker_node(name: str, worker):
    """包装独立子图，只向父图返回该分支的审查结果。"""
    def run(state: ParallelState) -> dict:
        """读取共享快照，保存以工作者名称区分的结果。"""
        result = worker.invoke(state)
        return {"workers": {name: {field: result[field] for field in WORKER_RESULT_FIELDS if field in result}}}
    # run：执行一条发现分支，避免把子图内部 State 覆盖回父图。

    return run
# _worker_node：将工作者接入并行父图，使分支之间只共享初始材料。


def build_review_graph(client, report_dir: Path, with_tools: bool = False, *, parallel: bool = False,
                       voting: bool = False, checks_profile: str | None = None, checks_config: CheckConfig | None = None,
                       security: bool = False, incremental_source: dict | None = None,
                       gitee_pr: GiteePullRequest | None = None):
    """构建发现图或带小组复核的评审图，固定材料在父图内准备一次。"""
    if checks_profile is not None and (not voting or checks_profile not in CHECK_PROFILES):
        raise InputError("自动检查需要启用评审主图并指定支持的检查配置。")
    if checks_config is not None and (not voting or checks_profile is not None):
        raise InputError("自定义检查需要启用评审主图，并单独选择检查配置。")
    if security and not voting:
        raise InputError("独立安全评审需要启用评审主图。")
    if incremental_source is not None and not voting:
        raise InputError("增量复审需要启用评审主图。")
    parallel = parallel or voting
    with_tools = with_tools or parallel
    prompt_version = TOOL_PROMPT_VERSION if with_tools else PROMPT_VERSION
    if parallel:
        prompt_version = PARALLEL_PROMPT_VERSION
    finish_discovery = "vote_on_candidates" if voting else "write_report"

    def prepare(state: LiveState) -> dict:
        """准备固定版本材料及本轮独立结果字段。"""
        state_update = {
            **prepare_node(state), "review_id": report_dir.name,
            "started_at": datetime.now(timezone.utc).isoformat(), "prompt_version": prompt_version,
            "model_messages": [], "raw_response": "", "finish_reason": None,
            "candidate_findings": None, "findings": [], "validation_errors": [],
            "validation_status": "not_run", "errors": [], "usage": None,
            "requested_model": client.model_name, "model_attempts": 0,
            "checks": {"build": "not_run", "tests": "not_run", "independent_review": "not_run"},
            "conversation": [], "tool_calls": [], "tool_trace": [], "context_gaps": [],
            "tool_attempts": 0, "model_history": [],
            "tool_schemas": TOOL_SCHEMAS if with_tools else [],
        }
        if voting:
            state_update["report_kind"] = "pipeline"
            if gitee_pr is not None:
                state_update["gitee_pr"] = gitee_pr
        return state_update
    # prepare：准备版本证据并初始化评审记录，不清空旧运行目录中的结果。

    def report(state: LiveState) -> dict:
        """无差异、失败和正常结果都生成可追溯的本地报告。"""
        finished = datetime.now(timezone.utc).isoformat()
        return {"finished_at": finished, "report_paths": write_reports({**state, "finished_at": finished}, report_dir)}
    # report：将证据、原始响应、候选和错误保存为 JSON 与 Markdown。

    def after_prepare(state: LiveState) -> str | list[str]:
        """有差异时收集材料，无差异时完成空报告所需的分支。"""
        if state["changed_files"]:
            return "collect"
        return ["report", "security"] if security else "report"
    # after_prepare：跳过空差异的模型请求。

    state_schema = ParallelState if parallel else LiveState
    if voting:
        state_schema = PipelineState
    builder = StateGraph(state_schema, input_schema=ReviewRequest)
    builder.add_node("prepare_review", prepare)
    builder.add_node("collect_context", context_node)
    builder.add_node("write_report", report, input_schema=state_schema)
    builder.add_edge(START, "prepare_review")
    prepared_routes = {"collect": "collect_context", "report": finish_discovery}
    if security:
        prepared_routes["security"] = "security_review"
    builder.add_conditional_edges("prepare_review", after_prepare, prepared_routes)
    if voting:
        pipeline_tail = "vote_on_candidates"
        checks_enabled = checks_profile is not None or checks_config is not None
        builder.add_node("vote_on_candidates", partial(apply_panel, panel=build_voting_graph(client)))
        if checks_enabled:
            runner = run_contract_checks if checks_config is None else partial(run_configured_checks, config=checks_config)
            builder.add_node("run_automated_checks", runner)
            builder.add_edge("vote_on_candidates", "run_automated_checks")
            pipeline_tail = "run_automated_checks"
        gate_inputs = [pipeline_tail]
        if security:
            child = StateGraph(LiveState)
            _add_worker_nodes(child, client, END, with_tools=True, security=True)
            child.add_edge(START, "review_change")
            builder.add_node("security_review", partial(run_security_review, worker=child.compile()))
            security_panel = build_voting_graph(client, system_prompt=SECURITY_VERIFICATION_PROMPT)
            builder.add_node("vote_on_security_candidates", partial(vote_on_security_candidates, panel=security_panel))
            builder.add_edge("collect_context", "security_review")
            builder.add_edge("security_review", "vote_on_security_candidates")
            gate_inputs.append("vote_on_security_candidates")
        builder.add_node("evaluate_review_gate", partial(evaluate_review_gate, require_security=security,
                                                         require_checks=checks_enabled))
        builder.add_edge(gate_inputs, "evaluate_review_gate")
        if incremental_source is None:
            builder.add_edge("evaluate_review_gate", "write_report")
        else:
            builder.add_node("recheck_previous_issues", partial(recheck_issues, source=incremental_source, client=client))
            builder.add_edge("evaluate_review_gate", "recheck_previous_issues")
            builder.add_edge("recheck_previous_issues", "write_report")
    if parallel:
        for name, focus in WORKER_FOCUS.items():
            child = StateGraph(LiveState)
            _add_worker_nodes(child, client, END, with_tools, focus)
            child.add_edge(START, "review_change")
            builder.add_node(name, _worker_node(name, child.compile()))
            builder.add_edge("collect_context", name)
        builder.add_node("merge_candidates", merge_workers)
        builder.add_edge(list(WORKER_FOCUS), "merge_candidates")
        builder.add_node("check_missing_evidence", partial(run_evidence_check, client=client))
        builder.add_node("merge_after_evidence", merge_workers)
        builder.add_conditional_edges("merge_candidates", route_after_discovery, {
            "check": "check_missing_evidence", "report": finish_discovery,
        })
        builder.add_edge("check_missing_evidence", "merge_after_evidence")
        builder.add_edge("merge_after_evidence", finish_discovery)
    else:
        _add_worker_nodes(builder, client, "write_report", with_tools)
        builder.add_edge("collect_context", "review_change")
    builder.add_edge("write_report", END)
    return builder.compile()
# build_review_graph：收集一次固定材料，按所选模式调度发现并保存一份报告。


def after_tools(state: LiveState) -> str:
    """工具完成后返回模型，预算等原因停止时直接报告。"""
    return "review" if state["status"] == "tools_done" else "done"
# after_tools：根据工具执行状态决定继续审查或结束分支。
