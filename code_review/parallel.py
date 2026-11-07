"""并行发现的分工和候选汇总。"""

from .findings import FIELDS
from .tool_loop import aggregate_usage


PARALLEL_PROMPT_VERSION = "parallel-discovery-v1"
WORKER_FOCUS = {
    "correctness": "优先检查边界、控制流、数据流和本次修改引入的行为回归。",
    "resource_contract": "优先检查资源生命周期、并发访问、接口契约和 head 中的项目规则。",
}
WORKER_RESULT_FIELDS = (
    "status", "model", "model_attempts", "model_elapsed_seconds", "usage", "model_messages", "model_history",
    "raw_response", "finish_reason", "candidate_findings", "findings", "validation_errors", "validation_status",
    "errors", "tool_trace", "tool_attempts", "context_gaps", "coverage",
)
FINDING_KEY_FIELDS = tuple(sorted(FIELDS))


def merge_workers(state: dict) -> dict:
    """按固定分支顺序合并结果，重复候选保留各自来源。"""
    workers = state["workers"]
    findings = {}
    for name in WORKER_FOCUS:
        worker = workers[name]
        if worker["status"] == "failed":
            continue
        for finding in worker["findings"]:
            key = tuple(finding[field] for field in FINDING_KEY_FIELDS)
            if key not in findings:
                findings[key] = {**finding, "id": f"F{len(findings) + 1:04d}", "sources": []}
            findings[key]["sources"].append({"worker": name, "finding_id": finding["id"]})

    statuses = {worker["status"] for worker in workers.values()}
    validation = {worker["validation_status"] for worker in workers.values()}
    models = {worker.get("model") for worker in workers.values()} - {None}
    elapsed = [worker.get("model_elapsed_seconds") for worker in workers.values()]
    retrieved = any(worker["tool_attempts"] for worker in workers.values())
    return {
        "status": next(iter(statuses)) if len(statuses) == 1 else "incomplete",
        "validation_status": next(iter(validation)) if len(validation) == 1 else "incomplete",
        "model": next(iter(models)) if len(models) == 1 else None,
        "findings": list(findings.values()),
        "model_attempts": sum(worker["model_attempts"] for worker in workers.values()),
        "tool_attempts": sum(worker["tool_attempts"] for worker in workers.values()),
        "usage": aggregate_usage(list(workers.values())),
        "model_elapsed_seconds": round(sum(elapsed), 3) if all(value is not None for value in elapsed) else None,
        "coverage": "changed_files_and_retrieved_context" if retrieved else state["coverage"],
        "errors": [f"{name}：{error}" for name in WORKER_FOCUS for error in workers[name]["errors"]],
        "context_gaps": [f"{name}：{gap}" for name in WORKER_FOCUS for gap in workers[name]["context_gaps"]],
        "validation_errors": [
            {**error, "worker": name} for name in WORKER_FOCUS for error in workers[name]["validation_errors"]
        ],
    }
# merge_workers：汇总候选、用量和缺口，保留各分支原始记录以及失败状态。
