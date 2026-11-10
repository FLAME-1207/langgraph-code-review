"""在交互终端收集人工决定，并按选择尝试一次 AI 修复。"""

from getpass import getuser
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from .git_input import InputError
from .human_review import resume_human_review
from .reports import create_report_dir


def _ask(prompt: str) -> str:
    print(prompt, end="", file=sys.stderr, flush=True)
    line = sys.stdin.readline()
    if not line:
        raise EOFError
    return line.strip()
# _ask：从终端读取选择，将提示留在标准错误以保持 JSON 输出可解析。


def _collect_decisions(human: dict) -> tuple[dict, tuple[str, str] | None] | None:
    decisions = []
    repairs = []
    for item in human["candidates"]:
        finding_id = item["id"]
        ordinary = finding_id.startswith("F")
        print(f"\n{finding_id} {item['title']!r}（{item['path']!r}:{item['start_line']}）", file=sys.stderr)
        print(f"影响　{item['impact']!r}\n证据　{item['evidence'][:500]!r}", file=sys.stderr)
        choices = "y 尝试 AI 修复，c 确认，r 驳回，回车稍后处理" if ordinary else "c 确认，r 驳回，回车稍后处理"
        while True:
            question = "是否让 AI 尝试修复？" if ordinary else "如何处理这条安全候选？"
            choice = _ask(f"{question} [{choices}] ").lower()
            if choice in ("", "n", "q"):
                return None
            if choice in ({"y", "c", "r"} if ordinary else {"c", "r"}):
                break
        if choice == "r":
            reason = ""
            while not reason:
                reason = _ask("请填写驳回理由：")
            action = "reject"
        elif choice == "c":
            action, reason = "confirm", "评审人在终端确认问题。"
        else:
            action, reason = "request_fix", "评审人在终端选择尝试 AI 修复。"
            repairs.append(item)
        decisions.append({"finding_id": finding_id, "action": action, "reason": reason})

    default_reviewer = getuser()
    reviewer = _ask(f"评审人 [{default_reviewer}]：") or default_reviewer
    target = None
    if repairs:
        selected = repairs[0]
        if len(repairs) > 1:
            by_id = {item["id"]: item for item in repairs}
            while True:
                chosen = _ask(f"本轮先修复哪条 {', '.join(by_id)} [{selected['id']}]：") or selected["id"]
                if chosen in by_id:
                    selected = by_id[chosen]
                    break
        path = _ask(f"修复文件 [{selected['path']}]：") or selected["path"]
        target = (selected["id"], path)
    return {"review_id": human["review_id"], "head_sha": human["head_sha"],
            "reviewer": reviewer, "decisions": decisions}, target
# _collect_decisions：逐条收集人工选择，并在多条待修问题中选定本轮的一份补丁。


def interact_with_human_review(human: dict, directory: Path, *, make_client, reports_root: str) -> tuple[dict, dict | None]:
    if human["status"] != "awaiting_human":
        return human, None
    print("\n人工处理。回车或 n 可暂停，本次尚未提交的选择会丢弃。", file=sys.stderr)
    try:
        collected = _collect_decisions(human)
    except (EOFError, KeyboardInterrupt):
        print(file=sys.stderr)
        collected = None
    if collected is None:
        print("人工处理仍处于暂停状态。", file=sys.stderr)
        return human, None

    decision, target = collected
    with TemporaryDirectory(prefix="review-decision-") as temporary:
        path = Path(temporary) / "decision.json"
        path.write_text(json.dumps(decision, ensure_ascii=False), encoding="utf-8")
        human = resume_human_review(str(directory), str(path))
    if target is None:
        return human, None
    from .repair import load_repair_input, run_repair
    finding_id, file = target
    try:
        repair_input = load_repair_input(human["report_paths"]["json"], None, finding_id, file)
        client = make_client()
        repair_dir = create_report_dir(reports_root)
        print(f"修复记录目录：{repair_dir}", file=sys.stderr, flush=True)
        return human, run_repair(repair_input, client, repair_dir)
    except InputError as exc:
        return human, {"status": "failed", "finding_id": finding_id, "target": file, "error": str(exc)}
# interact_with_human_review：复用现有检查点校验，保存人工决定后按需生成补丁。
