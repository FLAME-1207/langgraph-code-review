"""并行收集独立复核票并按阈值汇总。"""

from functools import partial
from operator import or_
from typing import Annotated, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from .context import ReviewContext
from .tool_loop import aggregate_usage
from .verification import PER_CANDIDATE_MODEL_CALLS, PER_CANDIDATE_TOOL_CALLS, verify_candidate
from .verification_output import VERIFICATION_PROMPT, VERIFICATION_PROMPT_VERSION


VOTERS = ("voter_1", "voter_2", "voter_3")
VOTE_THRESHOLD = 2
MAX_PANEL_CANDIDATES = 2
VERDICTS = ("confirmed", "rejected", "uncertain")
SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}
STAGE_METRICS = ("status", "model_attempts", "tool_attempts", "usage", "model_elapsed_seconds")


class VoteInput(TypedDict):
    context: ReviewContext
    candidate: dict
    voter: str


class PanelState(TypedDict, total=False):
    context: ReviewContext
    candidates: list[dict]
    ballots: Annotated[dict[str, dict], or_]
    verifications: list[dict]


def dispatch_votes(state: PanelState) -> list[Send]:
    """优先复核高严重性候选，同级沿用发现顺序。"""
    selected = sorted(state["candidates"], key=lambda item: SEVERITY_ORDER[item["severity"]])[:MAX_PANEL_CANDIDATES]
    return [
        Send("cast_vote", {"context": state["context"], "candidate": candidate, "voter": voter})
        for candidate in selected for voter in VOTERS
    ]
# dispatch_votes：预留有界的投票任务，每张票只接收一条候选和固定源码材料。


def cast_vote(state: VoteInput, *, client, system_prompt: str = VERIFICATION_PROMPT) -> dict:
    """为一条候选建立独立会话并复核。"""
    finding, voter = state["candidate"], state["voter"]
    record = verify_candidate(state["context"], finding, client, PER_CANDIDATE_MODEL_CALLS,
                              PER_CANDIDATE_TOOL_CALLS, system_prompt=system_prompt)
    return {"ballots": {f"{finding['id']}/{voter}": {"voter": voter, **record}}}
# cast_vote：把单次复核结论与独立工具证据保存为一张票。


def tally_votes(state: PanelState) -> dict:
    """只有达到阈值的有效票才能确认或驳回。"""
    ballots = state.get("ballots", {})
    results = []
    for candidate in state["candidates"]:
        finding_id = candidate["id"]
        keys = [f"{finding_id}/{voter}" for voter in VOTERS]
        votes = [ballots[key] for key in keys if key in ballots]
        counts = dict.fromkeys(VERDICTS, 0)
        for vote in votes:
            verdict = vote["verification_status"] if vote["status"] == "completed" else "uncertain"
            counts[verdict] += 1
        verdict = next((name for name in VERDICTS[:2] if counts[name] >= VOTE_THRESHOLD), "uncertain")
        evidence = []
        for vote in votes:
            if vote["status"] == "completed" and vote["verification_status"] == verdict:
                for quote in vote["evidence"]:
                    if quote not in evidence:
                        evidence.append(quote)
        complete = len(votes) == len(VOTERS) and all(vote["status"] == "completed" for vote in votes)
        reason = f"确认 {counts['confirmed']} 票，驳回 {counts['rejected']} 票，未决 {counts['uncertain']} 票。"
        if not votes:
            reason = "候选超出本轮复核小组的处理额度。"
        results.append({
            "finding_id": finding_id, "verification_status": verdict, "status": "completed" if complete else "incomplete",
            "reason": reason, "evidence": evidence, "vote_counts": counts, "votes": votes,
        })
    return {"verifications": results}
# tally_votes：按原候选顺序给出小组结论，保留未达阈值、失败及超出额度的记录。


def build_voting_graph(client, *, system_prompt: str = VERIFICATION_PROMPT):
    """构建并行投票、等待全部票后汇总的子图。"""
    builder = StateGraph(PanelState)
    builder.add_node("cast_vote", partial(cast_vote, client=client, system_prompt=system_prompt))
    builder.add_node("tally_votes", tally_votes)
    builder.add_conditional_edges(START, dispatch_votes, ["cast_vote"])
    builder.add_edge("cast_vote", "tally_votes")
    builder.add_edge("tally_votes", END)
    return builder.compile()
# build_voting_graph：编译复核小组子图，按候选和投票者并发分发。


def review_candidates(state: dict, *, panel, prompt_version: str = VERIFICATION_PROMPT_VERSION) -> dict:
    """运行一组候选的投票，汇总复核记录及成本。"""
    candidates = state["findings"]
    records = []
    if candidates:
        context = {key: state[key] for key in ReviewContext.__annotations__}
        context["coverage"] = "changed_files_only"
        result = panel.invoke({"context": context, "candidates": candidates}, {"max_concurrency": len(VOTERS)})
        records = result["verifications"]
    votes = [vote for record in records for vote in record["votes"]]
    history = [entry for vote in votes for entry in vote["model_history"]]
    elapsed = [entry.get("model_elapsed_seconds") for entry in history]
    status = "not_run"
    if records:
        status = "completed" if all(item["status"] == "completed" for item in records) else "incomplete"
    voting = {
        "status": status, "prompt_version": prompt_version, "panel_size": len(VOTERS),
        "threshold": VOTE_THRESHOLD, "max_candidates": MAX_PANEL_CANDIDATES,
        "model_attempts": len(history), "tool_attempts": sum(vote["tool_attempts"] for vote in votes),
        "usage": aggregate_usage(history) if history else None,
        "model_elapsed_seconds": round(sum(elapsed), 3) if history and all(value is not None for value in elapsed) else None,
    }
    groups = {verdict: [] for verdict in VERDICTS}
    for candidate, record in zip(candidates, records):
        verdict = record["verification_status"]
        groups[verdict].append({**candidate, "verification_status": verdict})
    retrieved = any("error" not in call["result"] for vote in votes for call in vote["tool_trace"])
    errors = [f"{vote['finding_id']}/{vote['voter']}：{error}" for vote in votes for error in vote["errors"]]
    errors.extend(f"{item['finding_id']}：{item['reason']}" for item in records if not item["votes"])
    gaps = [f"{vote['finding_id']}/{vote['voter']}：{gap}" for vote in votes for gap in vote["context_gaps"]]
    return {
        "candidates": candidates, "verifications": records, "voting": voting,
        "findings": groups["confirmed"], "rejected_findings": groups["rejected"], "uncertain_findings": groups["uncertain"],
        "verification_summary": {verdict: len(items) for verdict, items in groups.items()},
        "coverage": "changed_files_and_retrieved_context" if retrieved else state["coverage"],
        "errors": [*state["errors"], *errors], "context_gaps": [*state["context_gaps"], *gaps],
    }
# review_candidates：独立汇总一组候选的复核票、状态、原文引用和预算。


def apply_panel(state: dict, *, panel) -> dict:
    """合并普通发现与复核的状态和用量。"""
    review = review_candidates(state, panel=panel)
    discovery = {**{key: state.get(key) for key in STAGE_METRICS}, "head_sha": state["head_sha"]}
    voting = {**review["voting"], "head_sha": state["head_sha"]}
    status = voting["status"]
    stages = [stage for stage in (discovery, voting) if stage["model_attempts"]]
    times = [stage["model_elapsed_seconds"] for stage in stages]
    return {
        **review, "discovery": discovery, "voting": voting,
        "checks": {**state["checks"], "independent_review": status},
        "status": "incomplete" if status == "incomplete" else state["status"],
        "validation_status": "incomplete" if status == "incomplete" else state["validation_status"],
        "model_attempts": discovery["model_attempts"] + voting["model_attempts"],
        "tool_attempts": discovery["tool_attempts"] + voting["tool_attempts"],
        "usage": aggregate_usage(stages) if stages else None,
        "model_elapsed_seconds": round(sum(times), 3) if times and all(value is not None for value in times) else None,
    }
# apply_panel：把小组结论接回发现主图，保留两阶段成本与原候选。
