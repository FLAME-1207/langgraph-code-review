"""通过可持久化中断处理固定提交的开放与未决候选。"""

from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from .findings import unique_object
from .git_input import InputError


ACTIONS = ("confirm", "reject", "request_fix")
CHECKPOINT_NAME = "human-review.sqlite3"
MAX_DECISIONS_BYTES = 1024 * 1024


class HumanReviewState(TypedDict, total=False):
    request: dict
    original_gate: dict
    review_gate: dict
    decision: dict
    decided_at: str


def _validate_decision(raw: object, request: dict) -> dict:
    """验证版本、评审人和候选范围，统一决定的顺序。"""
    if not isinstance(raw, dict) or set(raw) != {"review_id", "head_sha", "reviewer", "decisions"}:
        raise InputError("决定必须包含 review_id、head_sha、reviewer 和 decisions。")
    if any(raw[key] != request[key] for key in ("review_id", "head_sha")):
        raise InputError("决定中的评审编号或 head 与检查点不符。")
    reviewer = raw["reviewer"]
    if not isinstance(reviewer, str) or not 1 <= len(reviewer.strip()) <= 100:
        raise InputError("请填写 1 到 100 字符的评审人标识。")
    items = raw["decisions"]
    if not isinstance(items, list) or len(items) != len(request["candidates"]):
        raise InputError("本轮每条待处理候选都需要一条决定。")
    expected = [item["id"] for item in request["candidates"]]
    accepted = {}
    for item in items:
        if not isinstance(item, dict) or set(item) != {"finding_id", "action", "reason"}:
            raise InputError("每条决定必须包含 finding_id、action 和 reason。")
        finding_id, action, reason = item["finding_id"], item["action"], item["reason"]
        if not isinstance(finding_id, str) or finding_id not in expected or finding_id in accepted:
            raise InputError("候选编号重复或不在本轮待处理范围内。")
        if action not in ACTIONS or not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 1000:
            raise InputError("请选择 confirm、reject 或 request_fix，并填写 1 到 1000 字符的理由。")
        accepted[finding_id] = {**item, "reason": reason.strip()}
    return {
        "review_id": request["review_id"], "head_sha": request["head_sha"], "reviewer": reviewer.strip(),
        "decisions": [accepted[finding_id] for finding_id in expected],
    }
# _validate_decision：只接受绑定到本轮快照且完整覆盖待处理候选的决定。


def _handle_findings(state: HumanReviewState) -> dict:
    """等待人工决定，再根据决定重新汇总开放候选。"""
    request = state["request"]
    decision = _validate_decision(interrupt(request), request)
    actions = {item["finding_id"]: item["action"] for item in decision["decisions"]}
    original = state["original_gate"]
    blockers = []
    for blocker in original["blockers"]:
        action = actions.get(blocker.get("finding_id"))
        if action == "reject":
            continue
        blockers.append({**blocker, "reason": "open_finding"} if action else blocker)
    components = {
        source: "passed" if status == "blocked" and not any(item["source"] == source for item in blockers) else status
        for source, status in original["components"].items()
    }
    gate = {**original, "status": "blocked" if blockers else "passed", "components": components, "blockers": blockers}
    return {"decision": decision, "decided_at": datetime.now(timezone.utc).isoformat(), "review_gate": gate}
# _handle_findings：中断等待决定，只更新候选阻塞，保留机器阶段的失败原因。


def _build_graph(checkpointer):
    builder = StateGraph(HumanReviewState)
    builder.add_node("handle_findings", _handle_findings)
    builder.add_edge(START, "handle_findings")
    builder.add_edge("handle_findings", END)
    return builder.compile(checkpointer=checkpointer)
# _build_graph：编译可跨进程恢复的人工处理图。


def _summary(state: HumanReviewState) -> dict:
    status = "completed" if "decision" in state else "awaiting_human"
    return {**state["request"], "status": status, "original_gate": state["original_gate"],
            **{key: state[key] for key in ("review_gate", "decision", "decided_at") if key in state}}
# _summary：输出检查点中的候选、原始门禁和处理结果。


def start_human_review(snapshot: dict, directory: Path) -> dict | None:
    """在本轮机器报告完成后，为可人工处理的候选创建检查点。"""
    gate = snapshot["review_gate"]
    pending = {item["finding_id"] for item in gate["blockers"] if "finding_id" in item}
    if not pending:
        return None
    security = snapshot.get("security_review", {})
    candidates = [
        item for result in (snapshot, security)
        for field in ("findings", "uncertain_findings") for item in result.get(field, [])
        if item["id"] in pending
    ]
    if {item["id"] for item in candidates} != pending or len(candidates) != len(pending):
        raise InputError("待处理候选与机器门禁记录不一致。")
    request = {"review_id": snapshot["review_id"], "head_sha": gate["head_sha"],
               "candidates": candidates, "report_paths": snapshot["report_paths"]}
    config = {"configurable": {"thread_id": request["review_id"]}}
    with SqliteSaver.from_conn_string(str(directory / CHECKPOINT_NAME)) as saver:
        result = _build_graph(saver).invoke({"request": request, "original_gate": gate, "review_gate": gate},
                                            config=config, durability="sync")
    return _summary(result)
# start_human_review：保存候选和固定提交，在首个 interrupt 处结束当前进程。


def resume_human_review(directory: str, decisions_path: str | None) -> dict:
    """查看或恢复检查点，串行处理同一评审的重复提交。"""
    run_dir = Path(directory).expanduser().resolve()
    checkpoint = run_dir / CHECKPOINT_NAME
    if not checkpoint.is_file():
        raise InputError("此评审目录没有人工处理检查点。")
    config = {"configurable": {"thread_id": run_dir.name}}
    # 独立 SQLite 文件只用于进程间互斥，不阻塞检查点数据库自身的写入。
    with closing(sqlite3.connect(run_dir / "human-review-lock.sqlite3", timeout=10)) as lock, lock:
        lock.execute("BEGIN IMMEDIATE")
        with SqliteSaver.from_conn_string(str(checkpoint)) as saver:
            graph = _build_graph(saver)
            saved = graph.get_state(config)
            if not saved.values or (not saved.interrupts and "decision" not in saved.values):
                raise InputError("此评审没有可恢复的人工处理状态。")
            if decisions_path is None:
                return _summary(saved.values)
            with Path(decisions_path).expanduser().open("rb") as stream:
                raw = stream.read(MAX_DECISIONS_BYTES + 1)
            if len(raw) > MAX_DECISIONS_BYTES:
                raise InputError("人工决定文件超过 1 MiB。")
            try:
                parsed = json.loads(raw, object_pairs_hook=unique_object)
            except (ValueError, RecursionError) as exc:
                raise InputError(f"人工决定不是有效的 JSON：{exc}") from exc
            decision = _validate_decision(parsed, saved.values["request"])
            if "decision" in saved.values:
                if decision != saved.values["decision"]:
                    raise InputError("此评审已保存另一份人工决定。")
                return _summary(saved.values)
            result = graph.invoke(Command(resume=decision), config=config, durability="sync")
            return _summary(result)
# resume_human_review：在新进程加载同一 thread_id，先校验输入再继续中断节点。
