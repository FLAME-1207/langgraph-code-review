"""将版本证据、原始输出和处理结果保存为本地独立运行记录。"""

from datetime import datetime, timezone
import json
from pathlib import Path
from uuid import uuid4


def create_report_dir(root: str | Path) -> Path:
    """在请求前创建新运行目录，先检查写入位置，不覆盖旧结果。"""
    root = Path(root).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    name = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:12]
    directory = root / name
    directory.mkdir()
    return directory
# create_report_dir：为本轮评审创建唯一目录，避免覆盖之前的原始记录。


def write_reports(state: dict, directory: Path) -> dict[str, str]:
    """保存完整 JSON 证据和便于阅读的 Markdown，使用独占创建。"""
    paths = {"json": str(directory / "review.json"), "markdown": str(directory / "review.md")}
    record = {**state, "report_paths": paths}
    with (directory / "review.json").open("x", encoding="utf-8") as stream:
        json.dump(record, stream, ensure_ascii=False, indent=2)
    title = "并行发现报告" if "workers" in state else "单路代码评审报告"
    pipeline = state.get("report_kind") == "pipeline"
    verification = pipeline or state.get("report_kind") == "verification"
    if verification:
        title = "并行发现与投票复核报告" if pipeline else "独立复核报告"
    qualification = "复核结论和引用已记录，审批由后续流程处理。" if verification else "候选未经独立语义复核。completed 仅表示流程和程序校验完成，不表示批准合并。"
    execution_note = "自动检查的命令、提交和日志见 review.json。" if "check_gate" in state else "未执行编译、测试或漏洞复现。"
    lines = [
        f"# {title}", "", f"运行：{state['review_id']}",
        f"状态：{state['status']}", f"版本：{state['base_sha']} → {state['head_sha']}",
        f"规则版本：{(state.get('review_rules') or {}).get('commit_sha', '未收集')}",
        f"覆盖：{state['coverage']}", f"校验：{state['validation_status']}",
        f"模型用量：{json.dumps(state.get('usage'), ensure_ascii=False)}", "",
        f"模型尝试：{state.get('model_attempts', 0)}；工具执行：{state.get('tool_attempts', 0)}",
        qualification,
        execution_note, "详细原始响应、证据快照与错误见 review.json。", "",
    ]
    if "gitee_pr" in state:
        pr = state["gitee_pr"]
        lines.extend([f"Gitee PR　[#{pr['number']}]({pr['url']})",
                      f"目标提交　`{pr['target_sha']}`，共同祖先　`{pr['merge_base_sha']}`", ""])
    if "review_gate" in state:
        gate = state["review_gate"]
        lines.extend([f"统一门禁　`{gate['status']}`", ""])
        for source, status in gate["components"].items():
            lines.append(f"- `{source}`　`{status}`")
        for item in gate["blockers"]:
            location = item.get("finding_id") or item.get("issue_id") or item.get("check") or item.get("phase", "")
            lines.append(f"- 阻塞项　`{item['source']}`　`{item['reason']}` {location}".rstrip())
        lines.append("")
    if "incremental_review" in state:
        incremental = state["incremental_review"]
        lines.extend(["## 增量复审", "",
                      f"第 {incremental['round']} 轮，来源评审　`{incremental['source_review_id']}`",
                      f"模型 {incremental['model_attempts']} 次，工具 {incremental['tool_attempts']} 次", ""])
        for issue in incremental["issues"]:
            lines.append(f"- `{issue['issue_id']}`　`{issue['outcome']}`　{issue['reason']}")
        lines.append("")
    if "check_gate" in state:
        gate = state["check_gate"]
        lines.extend([f"自动检查门禁　`{gate['status']}`", ""])
        for name, result in state["check_results"].items():
            lines.append(f"- `{name}`　`{result['status']}`，退出码 {result['exit_code']}")
        for blocker in gate["blockers"]:
            lines.append(f"- 阻塞项 `{blocker['check']}`　`{blocker['reason']}`")
        lines.append("")
    for name, worker in state.get("workers", {}).items():
        lines.append(f"- `{name}`　{worker['status']}，模型 {worker['model_attempts']} 次，工具 {worker['tool_attempts']} 次")
    if state.get("workers"):
        lines.append("")
    if "evidence_check" in state:
        check = state["evidence_check"]
        lines.extend([
            f"- 定向补查　{check['status']}，模型 {check['model_attempts']} 次，工具 {check['tool_attempts']} 次",
            f"- 补查计划　{json.dumps(check['plan'], ensure_ascii=False)}", "",
        ])
    verdicts = {item["finding_id"]: item for item in state.get("verifications", [])}
    displayed = state["candidates"] if verification else state["findings"]
    if verification:
        if pipeline:
            voting = state["voting"]
            lines.append(f"投票规则　每条 {voting['panel_size']} 票，阈值 {voting['threshold']} 票")
        else:
            lines.append(f"来源运行　{state['source_review_id']}")
        lines.extend([f"复核统计　{json.dumps(state['verification_summary'])}", ""])
    for finding in displayed:
        status = verdicts[finding["id"]]["verification_status"] if verification else "unverified"
        lines.extend([
            f"## {finding['id']} {finding['title']}", "",
            f"位置：{finding['path']}:{finding['start_line']}-{finding['end_line']}",
            f"严重程度：{finding['severity']}；来源：{finding['origin']}；复核：{status}",
            f"触发条件：{finding['trigger']}", f"影响：{finding['impact']}",
            f"源码证据：{finding['evidence']}", f"建议：{finding['suggested_fix']}", "",
        ])
        if "sources" in finding:
            sources = ", ".join(f"{item['worker']}/{item['finding_id']}" for item in finding["sources"])
            lines.extend([f"发现分支　{sources}", ""])
        if verification:
            verdict = verdicts[finding["id"]]
            lines.extend([f"复核理由　{verdict['reason']}", ""])
            for vote in verdict.get("votes", []):
                lines.append(f"- `{vote['voter']}`　`{vote['verification_status']}`　{vote['reason']}")
            if verdict.get("votes"):
                lines.append("")
            for item in verdict["evidence"]:
                lines.extend([
                    f"引用　{item['version']} {item['path']} 行 {item['start_line']}–{item['end_line']}",
                    f"提交　{item['commit_sha']}", "", "```cpp", item["quote"], "```", "",
                ])
    if not displayed:
        if pipeline and state["status"] == "completed":
            lines.append("发现阶段没有提交候选，复核小组未启动。")
        elif verification and not pipeline:
            lines.append("来源报告中没有待复核候选。")
        elif state["status"] == "completed":
            lines.append("本轮模型未报告候选问题，不保证代码没有缺陷。")
        elif state["status"] == "no_changes":
            lines.append("没有待审查差异，未调用模型。")
        else:
            lines.append("本轮失败或不完整，不能解释为未发现问题。")
    if "security_review" in state:
        security = state["security_review"]
        gate = state["security_gate"]
        lines.extend(["", "## 独立安全评审", "",
                      f"提交　`{security['head_sha']}`",
                      f"发现　`{security['status']}`，复核　`{security['voting']['status']}`，门禁　`{gate['status']}`",
                      f"发现模型 {security['model_attempts']} 次，工具 {security['tool_attempts']} 次",
                      f"复核模型 {security['voting']['model_attempts']} 次，工具 {security['voting']['tool_attempts']} 次", ""])
        verdicts = {record["finding_id"]: record for record in security["verifications"]}
        for item in security["candidates"]:
            verdict = verdicts[item["id"]]
            lines.extend([f"### {item['id']} {item['title']}", "",
                          f"位置　{item['path']}:{item['start_line']}-{item['end_line']}，严重程度　{item['severity']}",
                          f"复核　`{verdict['verification_status']}`，{verdict['reason']}",
                          f"触发条件　{item['trigger']}", f"影响　{item['impact']}",
                          "", "```cpp", item["evidence"], "```", "", f"建议　{item['suggested_fix']}", ""])
            for vote in verdict["votes"]:
                lines.append(f"- `{vote['voter']}`　`{vote['verification_status']}`　{vote['reason']}")
            if verdict["votes"]:
                lines.append("")
        for blocker in gate["blockers"]:
            lines.append(f"- 阻塞项　`{blocker['reason']}` {blocker.get('finding_id', '')}".rstrip())
    lines.extend(["", "## 处理错误", "", json.dumps({
        "errors": state["errors"], "validation_errors": state["validation_errors"],
        "context_gaps": state.get("context_gaps", []),
    }, ensure_ascii=False, indent=2)])
    with (directory / "review.md").open("x", encoding="utf-8") as stream:
        stream.write("\n".join(lines) + "\n")
    return paths
# write_reports：保存带固定版本、原始响应及错误的报告，失败与零候选分别说明。
