"""汇总绑定到同一提交的评审和自动检查结果。"""


def _ordinary_blockers(state: dict, *, no_changes: bool) -> list[dict]:
    """检查普通发现与投票的状态，并保留开放和未决问题。"""
    blockers = []
    expected = {
        "discovery": "no_changes" if no_changes else "completed",
        "voting": "completed" if state.get("candidates") else "not_run",
    }
    for phase, expected_status in expected.items():
        result = state.get(phase)
        if result is None:
            reason = "missing"
        elif result.get("head_sha") != state["head_sha"]:
            reason = "head_mismatch"
        elif result.get("status") != expected_status:
            reason = result.get("status", "missing_status")
        else:
            continue
        blockers.append({"phase": phase, "reason": reason})
    if any(item["reason"] in {"missing", "head_mismatch"} for item in blockers):
        return blockers
    for field, reason in (("findings", "open_finding"), ("uncertain_findings", "unresolved_finding")):
        blockers.extend({"finding_id": item["id"], "reason": reason} for item in state.get(field, []))
    return blockers
# _ordinary_blockers：普通复核按阶段校验提交、完成状态和候选结论。


def _checked_blockers(gate: dict | None, head_sha: str, expected_status: str) -> list[dict]:
    """只采用来自目标提交的子门禁结论。"""
    if gate is None:
        return [{"reason": "missing"}]
    if gate.get("head_sha") != head_sha:
        return [{"reason": "head_mismatch"}]
    if gate.get("blockers"):
        return gate["blockers"]
    if gate.get("status") != expected_status:
        return [{"reason": gate.get("status", "missing_status")}]
    return []
# _checked_blockers：保留同一提交的子门禁阻塞明细，缺失或版本不符时阻塞。


def evaluate_review_gate(state: dict, *, require_security: bool, require_checks: bool) -> dict:
    """汇总本次主图要求的各项检查，给出一个本地退出结论。"""
    head_sha = state["head_sha"]
    no_changes = not state["changed_files"]
    review_status = "not_applicable" if no_changes else "passed"
    components = {
        "ordinary_review": review_status, "security_review": "not_required", "automated_checks": "not_required",
    }
    results = {"ordinary_review": _ordinary_blockers(state, no_changes=no_changes)}
    if require_security:
        components["security_review"] = review_status
        results["security_review"] = _checked_blockers(state.get("security_gate"), head_sha, review_status)
    if require_checks:
        components["automated_checks"] = "passed"
        results["automated_checks"] = _checked_blockers(state.get("check_gate"), head_sha, "passed")
    blockers = []
    for source, items in results.items():
        if items:
            components[source] = "blocked"
            blockers.extend({"source": source, **item} for item in items)
    status = "blocked" if blockers else ("passed" if require_checks else review_status)
    return {"review_gate": {"head_sha": head_sha, "status": status, "components": components, "blockers": blockers}}
# evaluate_review_gate：汇总普通复核、安全复核和已启用的必需检查。
