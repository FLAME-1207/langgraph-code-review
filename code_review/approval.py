"""按变更风险计算人工审批名额，保存绑定到固定提交的审批。"""

from contextlib import closing
from datetime import datetime, timezone
from fnmatch import fnmatchcase
import json
from pathlib import Path
import re
import sqlite3

from .findings import unique_object
from .git_input import InputError


APPROVAL_DB = "approvals.sqlite3"
PATH_FIELDS = ("low_risk_paths", "sensitive_paths", "high_risk_paths")
IDENTITY_FIELDS = ("trusted_authors", "reviewers")
REQUIRED_BY_RISK = {"none": 0, "low": 0, "medium": 1, "high": 2}


def _read_object(path: str) -> dict:
    with Path(path).expanduser().open("rb") as stream:
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise InputError("审批 JSON 文件超过 64 KiB。")
    try:
        data = json.loads(raw, object_pairs_hook=unique_object)
    except (ValueError, RecursionError) as exc:
        raise InputError(f"审批 JSON 无效：{exc}") from exc
    if not isinstance(data, dict):
        raise InputError("审批 JSON 必须是对象。")
    return data
# _read_object：读取有大小上限且拒绝重复键的审批 JSON。


def _identity(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", value):
        raise InputError("作者和审批人标识须为 1 至 64 位字母、数字、点、下划线或连字符，首位为字母或数字。")
    return value.lower()
# _identity：归一化本地人员标识，避免大小写不同导致重复计票。


def read_risk_policy(path: str) -> dict:
    policy = _read_object(path)
    if set(policy) != set(PATH_FIELDS + IDENTITY_FIELDS):
        raise InputError("风险配置需要 low_risk_paths、sensitive_paths、high_risk_paths、trusted_authors 和 reviewers。")
    for field in PATH_FIELDS + IDENTITY_FIELDS:
        values = policy[field]
        if not isinstance(values, list) or len(values) > 100 or any(
            not isinstance(item, str) or not item or item != item.strip() or "\0" in item for item in values
        ):
            raise InputError(f"{field} 必须是最多 100 项的非空字符串数组。")
        if field in IDENTITY_FIELDS:
            policy[field] = [_identity(item) for item in values]
        elif any(item.startswith("/") or "\\" in item or ".." in item.split("/") for item in values):
            raise InputError(f"{field} 只接受 Git 仓库相对路径模式。")
        if len(set(policy[field])) != len(policy[field]):
            raise InputError(f"{field} 包含重复项。")
    return policy
# read_risk_policy：从本地读取并校验路径规则与人员名单。


def load_risk_policy(path: str, author: str) -> tuple[dict, str]:
    return read_risk_policy(path), _identity(author)
# load_risk_policy：校验由调用者提供的路径规则、人员名单和作者标识。


def classify_risk(changed_files: list[dict], policy: dict, author: str) -> dict:
    paths = [item["path"] for item in changed_files]
    matches = {field: [path for path in paths if any(fnmatchcase(path, pattern) for pattern in policy[field])]
               for field in PATH_FIELDS}
    if not paths:
        tier = "none"
    elif matches["high_risk_paths"]:
        tier = "high"
    elif matches["sensitive_paths"] or len(matches["low_risk_paths"]) != len(paths):
        tier = "medium"
    else:
        tier = "low"
    trusted = author in policy["trusted_authors"]
    required = REQUIRED_BY_RISK[tier] if trusted or not paths else 2
    return {"tier": tier, "author": author, "trusted_author": trusted,
            "required_approvals": required, "matched_paths": matches}
# classify_risk：先按变更路径分级，再按可信作者规则计算审批人数。


def _summary(record: dict, gate: dict, approvals: list[dict]) -> dict:
    required = record["risk"]["required_approvals"]
    remaining = max(0, required - len(approvals))
    status = "pending" if remaining else ("approved" if required else "not_required")
    components = {**gate["components"], "human_approval": "blocked" if remaining else
                  ("passed" if required else "not_required")}
    blockers = list(gate["blockers"])
    if remaining:
        blockers.append({"source": "human_approval", "reason": "missing_approvals", "remaining": remaining})
    return {
        "review_id": record["review_id"], "head_sha": record["head_sha"], "status": status,
        "risk": record["risk"], "approvals": approvals, "remaining_approvals": remaining,
        "review_gate": {**gate, "status": "blocked" if blockers else gate["status"],
                        "components": components, "blockers": blockers},
    }
# _summary：将剩余审批名额与已有门禁合并，保留其他阻塞。


def start_approval(snapshot: dict, directory: Path, policy: dict, author: str) -> dict:
    gate = snapshot["review_gate"]
    if gate["head_sha"] != snapshot["head_sha"]:
        raise InputError("机器门禁与本轮提交不符。")
    record = {"review_id": snapshot["review_id"], "head_sha": snapshot["head_sha"], "gate": gate,
              "risk": classify_risk(snapshot["changed_files"], policy, author), "policy": policy}
    with closing(sqlite3.connect(directory / APPROVAL_DB)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE run (id INTEGER PRIMARY KEY CHECK (id = 1), record TEXT NOT NULL)")
        db.execute("CREATE TABLE approvals (reviewer TEXT PRIMARY KEY, reason TEXT NOT NULL, approved_at TEXT NOT NULL)")
        db.execute("INSERT INTO run VALUES (1, ?)", (json.dumps(record, ensure_ascii=False),))
    return _summary(record, gate, [])
# start_approval：冻结本轮风险结果、名单和机器门禁，初始化单次运行的审批数据库。


def review_approval(directory: str | Path, approval_path: str | None = None) -> dict:
    run_dir = Path(directory).expanduser().resolve()
    path = run_dir / APPROVAL_DB
    if not path.is_file():
        raise InputError("此评审没有启用风险审批。")
    data = _read_object(approval_path) if approval_path is not None else None
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=10)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        record = json.loads(db.execute("SELECT record FROM run WHERE id = 1").fetchone()[0])
        if record["review_id"] != run_dir.name:
            raise InputError("审批记录与运行目录不符。")
        gate = record["gate"]
        if (run_dir / "human-review.sqlite3").is_file():
            from .human_review import resume_human_review
            human = resume_human_review(str(run_dir), None)
            if human["review_id"] != record["review_id"] or human["head_sha"] != record["head_sha"]:
                raise InputError("人工处理结果与审批版本不符。")
            gate = human["review_gate"]
        if gate["head_sha"] != record["head_sha"]:
            raise InputError("门禁结果与审批版本不符。")
        if data is not None:
            _record_approval(db, record, gate, data)
        approvals = [{"reviewer": reviewer, "reason": reason, "approved_at": approved_at}
                     for reviewer, reason, approved_at in db.execute(
                         "SELECT reviewer, reason, approved_at FROM approvals ORDER BY approved_at, reviewer"
                     )]
        return _summary(record, gate, approvals)
# review_approval：跨进程查询或提交审批，合并同一版本的最新人工问题处理结果。


def _record_approval(db: sqlite3.Connection, record: dict, gate: dict, data: dict) -> None:
    if set(data) != {"review_id", "head_sha", "reviewer", "reason"}:
        raise InputError("审批需要 review_id、head_sha、reviewer 和 reason。")
    if any(data[key] != record[key] for key in ("review_id", "head_sha")):
        raise InputError("审批中的评审编号或 head 与原运行不符。")
    reviewer = _identity(data["reviewer"])
    reason = data["reason"]
    if reviewer not in record["policy"]["reviewers"] or not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 1000:
        raise InputError("审批需要名单中的审批人，并填写 1 至 1000 字符的理由。")
    if not record["risk"]["required_approvals"]:
        raise InputError("本次变更不需要人工审批。")
    if gate["status"] != "passed":
        raise InputError("请先处理评审或自动检查的阻塞。")
    existing = db.execute("SELECT reason FROM approvals WHERE reviewer = ?", (reviewer,)).fetchone()
    if existing is None:
        db.execute("INSERT INTO approvals VALUES (?, ?, ?)",
                   (reviewer, reason.strip(), datetime.now(timezone.utc).isoformat()))
    elif existing[0] != reason.strip():
        raise InputError("该审批人已有审批记录。")
# _record_approval：只记录同一提交的合格审批，每位审批人只计一次。
