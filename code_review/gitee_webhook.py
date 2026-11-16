"""接收 Gitee PR 事件、排队评审并发布固定版本的摘要。"""

import argparse
from contextlib import closing, contextmanager
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import sqlite3
import sys
from threading import Event, Thread

from .checks import CHECK_PROFILES, load_check_config
from .gitee_ci import run_contract_ci
from .gitee_pr import SHA_PATTERN, load_gitee_pr, post_pr_comment, resolve_gitee_origin
from .git_input import InputError, run_git
from .reports import create_report_dir


MAX_EVENT_BYTES = 512 * 1024
WEBHOOK_PATH = "/webhooks/gitee"


def _pr_event(payload: dict, repository: str) -> dict | None:
    hook = payload.get("hook_name")
    action = payload.get("action")
    if hook not in ("pull_request", "merge_request_hooks"):
        return None
    if action not in ("open", "update", "reopened") and not (hook == "merge_request_hooks" and action is None):
        return None
    try:
        pull = payload["pull_request"]
        if action is None and pull.get("state") != "open":
            return None
        base, head = pull["base"], pull["head"]
        number = pull["number"]
        target_ref = base.get("ref") or pull.get("target_branch")
        target_sha = base.get("sha") or (base.get("last_commit") or {}).get("sha")
        head_sha = head.get("sha") or (head.get("last_commit") or {}).get("sha")
        repositories = (base.get("repo"), payload.get("repository"), payload.get("project"),
                        payload.get("target_repo"), payload.get("repo"))
        names = (item.get("path_with_namespace") or item.get("full_name") for item in repositories if isinstance(item, dict))
        target = next((name for name in names if isinstance(name, str) and name), "")
    except (KeyError, TypeError, AttributeError) as exc:
        raise InputError("PR 事件缺少分支或提交字段。") from exc
    if target.casefold() != repository.casefold():
        raise InputError("PR 事件不属于配置的目标仓库。")
    if (type(number) is not int or not 0 < number <= 2**63 - 1 or not isinstance(target_ref, str) or not target_ref
            or any(not isinstance(sha, str) or SHA_PATTERN.fullmatch(sha) is None for sha in (target_sha, head_sha))):
        raise InputError("PR 事件必须包含有效编号、目标分支和完整提交哈希。")
    return {"repository": repository.casefold(), "number": number, "head_sha": head_sha,
            "target_ref": target_ref, "target_sha": target_sha}
# _pr_event：按 Gitee 事件字段提取固定版本，忽略评审、合并和评论等动作。


@contextmanager
def _database(path: Path):
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.row_factory = sqlite3.Row
        yield connection
# _database：每次操作独立打开 SQLite 连接，异常时回滚并关闭。


def _init_queue(path: Path) -> None:
    with _database(path) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY, repository TEXT NOT NULL, number INTEGER NOT NULL,
            head_sha TEXT NOT NULL, target_ref TEXT NOT NULL, target_sha TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'queued', report_path TEXT, comment_id INTEGER, error TEXT,
            UNIQUE(repository, number, head_sha, target_ref, target_sha)
        )""")
# _init_queue：保存每个 PR 版本的任务和结果，同版本由数据库唯一约束去重。


def _enqueue(path: Path, event: dict, *, retry_legacy_skip: bool = False) -> dict:
    with _database(path) as db:
        db.execute("""INSERT INTO jobs (repository, number, head_sha, target_ref, target_sha)
            VALUES (:repository, :number, :head_sha, :target_ref, :target_sha) ON CONFLICT DO NOTHING""", event)
        job = db.execute("""SELECT id, status FROM jobs WHERE repository=:repository AND number=:number
            AND head_sha=:head_sha AND target_ref=:target_ref AND target_sha=:target_sha""", event).fetchone()
        if retry_legacy_skip and job["status"] == "superseded":
            retried = db.execute("""UPDATE jobs SET status='queued' WHERE id=?
                AND report_path IS NULL AND error IS NULL""", (job["id"],)).rowcount
            if retried:
                return {"job_id": job["id"], "status": "queued"}
        return {"job_id": job["id"], "status": job["status"]}
# _enqueue：按版本去重，重投递时允许旧版无报告且无原因的跳过任务重新核对。


def _claim(path: Path) -> dict | None:
    with _database(path) as db:
        db.execute("BEGIN IMMEDIATE")
        job = db.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
        if job is None:
            return None
        db.execute("UPDATE jobs SET status='running' WHERE id=?", (job["id"],))
        return dict(job)
# _claim：在同一事务内领取最早的任务，避免并发执行同一个事件。


def _save_job(path: Path, job: dict, status: str, *, report: str | None = None,
              comment_id: int | None = None, error: str | None = None) -> None:
    with _database(path) as db:
        db.execute("""UPDATE jobs SET status=?, report_path=coalesce(?, report_path),
            comment_id=coalesce(?, comment_id), error=? WHERE id=?""", (status, report, comment_id, error, job["id"]))
    print(f"Gitee PR #{job['number']}，任务 {job['id']}，{job['head_sha'][:7]}，{status}"
          + (f"，报告 {report}" if report else "") + (f"，{error}" if error else ""), flush=True)
# _save_job：记录处理状态、报告和评论编号，日志只包含任务摘要。


def _matches_source(pr: dict, job: dict) -> bool:
    return (pr["state"] == "open" and pr["repository"].casefold() == job["repository"]
            and all(pr[key] == job[key] for key in ("number", "head_sha", "target_ref")))
# _matches_source：核对开放 PR 的仓库、编号、源提交和目标分支。


def _matches(pr: dict, job: dict) -> bool:
    return _matches_source(pr, job) and pr["target_sha"] == job["target_sha"]
# _matches：核对已经固定的源提交与目标提交，供评审结果和评论发布使用。


def _previous_report(path: Path, job: dict, repo: Path, pr: dict) -> str | None:
    with _database(path) as db:
        reports = db.execute("""SELECT report_path FROM jobs WHERE repository=:repository AND number=:number
            AND target_ref=:target_ref AND report_path IS NOT NULL AND head_sha != :head_sha
            ORDER BY id DESC""", job).fetchall()
    for row in reports:
        source = row["report_path"]
        if not Path(source).is_file():
            continue
        report = json.loads(Path(source).read_text(encoding="utf-8"))
        previous = report["gitee_pr"]
        if previous["merge_base_sha"] != pr["merge_base_sha"]:
            continue
        old_head = previous["head_sha"]
        ancestors = run_git(repo, "merge-base", "--all", old_head, pr["head_sha"], allow_no_matches=True).splitlines()
        if old_head.encode("ascii") in ancestors:
            return source if report["status"] in ("completed", "no_changes") else None
    return None
# _previous_report：选择同一 PR 中最近且版本兼容的已完成报告，供增量复审使用。


def _run_review(repo: str, pr: dict, intent: str, prior: str | None, directory: Path, options: dict) -> dict:
    from .__main__ import _make_model_client
    from .incremental import load_incremental_source
    from .review_graph import build_review_graph

    source = None
    if prior is not None:
        source = load_incremental_source(
            prior, repo, pr["head_sha"], security=options["security"],
            checks=bool(options["checks_profile"] or options["checks_config"]), approval=False, gitee_pr=pr,
        )
    graph = build_review_graph(_make_model_client(), directory, voting=True, incremental_source=source, gitee_pr=pr, **options)
    return graph.invoke({"repo": repo, "base": source["base_sha"] if source else pr["merge_base_sha"],
                         "head": pr["head_sha"], "intent": intent})
# _run_review：复用评审主图、增量复审和已启用的检查，对事件固定提交生成报告。


def _comment(report: dict) -> str:
    pr, gate = report["gitee_pr"], report["review_gate"]
    old_issues = report.get("incremental_review", {}).get("issues", [])
    resolved = sum(item["outcome"] == "resolved" for item in old_issues)
    checks = report["checks"]
    lines = ["### LangGraph 评审", "", f"源提交 `{pr['head_sha']}`", f"目标提交 `{pr['target_sha']}`",
             f"评审运行 `{report['review_id']}`", "", f"本地评审门禁 `{gate['status']}`",
             f"构建 `{checks['build']}`，测试 `{checks['tests']}`",
             f"确认候选 {len(report['findings'])} 条，待定候选 {len(report['uncertain_findings'])} 条",
             f"旧问题已解决 {resolved}/{len(old_issues)} 条，门禁阻塞项 {len(gate['blockers'])} 条"]
    for blocker in gate["blockers"][:10]:
        subject = blocker.get("finding_id") or blocker.get("issue_id") or blocker.get("check") or blocker.get("phase")
        lines.append(f"- `{blocker['source']}` · `{blocker['reason']}`" + (f" · `{subject}`" if subject else ""))
    return "\n".join(lines) + "\n"
# _comment：将固定版本、检查与问题数量整理成 PR 摘要。


def _process_job(path: Path, root: Path, repo: str, job: dict, options: dict, publish: bool,
                 *, publish_contract_ci: bool = False) -> None:
    report_path = None
    sending = False
    try:
        repo, pr, intent = load_gitee_pr(repo, job["number"])
        if not _matches_source(pr, job):
            _save_job(path, job, "superseded", error="当前 PR 的状态、源提交或目标分支与事件不一致。")
            return
        if pr["target_sha"] != job["target_sha"]:
            current = _enqueue(path, {**job, "target_sha": pr["target_sha"]})
            _save_job(path, job, "superseded", error=(
                f"事件目标提交 {job['target_sha'][:7]}，Gitee 当前目标提交 {pr['target_sha'][:7]}，"
                f"对应任务 {current['job_id']}。"
            ))
            return
        head_repository = pr.get("head_repository")
        if (options["checks_profile"] or options["checks_config"] or publish_contract_ci) and (
            not isinstance(head_repository, str) or head_repository.casefold() != job["repository"]
        ):
            raise InputError("Webhook 本机构建只执行同仓库 PR，跨 Fork 的检查请交给隔离的 CI 环境。")
        directory = create_report_dir(root)
        if publish_contract_ci:
            try:
                ci = run_contract_ci(repo, pr, directory)
                publication = ci["publication"]
                detail = publication.get("error") or f"检查项 #{publication['check_run_id']}"
                print(f"Gitee PR #{job['number']}，cpp-contract {ci['conclusion']}，"
                      f"{publication['status']}，{detail}，报告 {ci['report_path']}", flush=True)
            except (InputError, OSError) as exc:
                print(f"Gitee PR #{job['number']}，cpp-contract 未完成，{exc}", file=sys.stderr, flush=True)
        previous = _previous_report(path, job, Path(repo), pr)
        report = _run_review(repo, pr, intent, previous, directory, options)
        report_path = report["report_paths"]["json"]
        if not _matches(report["gitee_pr"], job) or report["review_gate"]["head_sha"] != job["head_sha"]:
            raise InputError("评审报告与 Webhook 任务的固定版本不一致。")
        body = _comment(report)
        (directory / "pr-comment.md").write_text(body, encoding="utf-8")
        _save_job(path, job, "reviewed", report=report_path)
        if publish:
            _, current, _ = load_gitee_pr(repo, job["number"])
            if not _matches(current, job):
                _save_job(path, job, "superseded")
                return
            _save_job(path, job, "publishing")
            sending = True
            comment_id = post_pr_comment(pr, body)
            _save_job(path, job, "published", comment_id=comment_id)
    except InputError as exc:
        _save_job(path, job, "publish_failed" if sending else "failed", report=report_path, error=str(exc))
    except Exception as exc:
        _save_job(path, job, "publish_failed" if sending else "failed", report=report_path, error=type(exc).__name__)
# _process_job：核对事件版本，按配置发布源提交检查，保存评审报告并发布评论。


def _serve_handler(path: Path, repository: str, password: bytes):
    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        def _respond(self, status: int, body: dict) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        # _respond：返回简短的 JSON 状态，供 Gitee 确认接收结果。

        def do_POST(self) -> None:
            if self.path != WEBHOOK_PATH:
                self._respond(404, {"error": "unknown_path"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= MAX_EVENT_BYTES:
                    self._respond(413, {"error": "invalid_length"})
                    return
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict):
                    raise InputError("事件必须是 JSON 对象。")
                token = payload.get("password") or self.headers.get("X-Gitee-Token", "")
                if not isinstance(token, str) or not compare_digest(token.encode("utf-8"), password):
                    self._respond(403, {"error": "invalid_password"})
                    return
                if self.headers.get("X-Gitee-Ping", "").lower() == "true":
                    self._respond(200, {"status": "ping"})
                    return
                event = _pr_event(payload, repository)
                if event is None:
                    self._respond(200, {"status": "ignored"})
                    return
                self._respond(202, _enqueue(path, event, retry_legacy_skip=True))
            except (ValueError, RecursionError, TimeoutError):
                self._respond(400, {"error": "invalid_event"})
            except sqlite3.Error:
                self._respond(503, {"error": "queue_unavailable"})
        # do_POST：校验密码后响应测试投递，真实 PR 则校验仓库和版本后入队。

    return Handler
# _serve_handler：创建只接收已配置仓库 PR 事件的 HTTP 处理器。


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="接收 Gitee PR Webhook 并在后台评审")
    parser.add_argument("--repo", required=True, help="用于评审的 Gitee 仓库本地副本")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--reports-dir", default="reports/gitee-webhook")
    parser.add_argument("--security-review", action="store_true")
    parser.add_argument("--publish-comments", action="store_true", help="在 Gitee PR 发布评审摘要")
    parser.add_argument("--publish-contract-ci", action="store_true", help="运行并发布源提交的 cpp-contract 检查")
    checks = parser.add_mutually_exclusive_group()
    checks.add_argument("--checks-profile", choices=CHECK_PROFILES)
    checks.add_argument("--checks-config")
    args = parser.parse_args(argv)
    password = os.environ.get("GITEE_WEBHOOK_PASSWORD", "")
    if not password:
        parser.error("请设置 GITEE_WEBHOOK_PASSWORD，值与 Gitee WebHook 密码一致。")
    if not os.environ.get("DEEPSEEK_API_KEY", "").strip():
        parser.error("请设置 DEEPSEEK_API_KEY，供后台评审使用。")
    if args.publish_comments and not os.environ.get("GITEE_TOKEN", "").strip():
        parser.error("--publish-comments 需要设置有评论权限的 GITEE_TOKEN。")
    if args.publish_contract_ci and not os.environ.get("GITEE_TOKEN", "").strip():
        parser.error("--publish-contract-ci 需要设置有权创建检查项的 GITEE_TOKEN。")
    try:
        repo, repository = resolve_gitee_origin(args.repo)
        options = {"security": args.security_review, "checks_profile": args.checks_profile,
                   "checks_config": load_check_config(args.checks_config) if args.checks_config else None}
        root = Path(args.reports_dir).expanduser().resolve()
        root.mkdir(parents=True, exist_ok=True)
        database = root / "jobs.sqlite3"
        _init_queue(database)
        stop = Event()

        def worker() -> None:
            while not stop.is_set():
                try:
                    job = _claim(database)
                    if job is not None:
                        _process_job(database, root, str(repo), job, options, args.publish_comments,
                                     publish_contract_ci=args.publish_contract_ci)
                        continue
                except sqlite3.Error as exc:
                    print(f"Webhook 队列不可用，{type(exc).__name__}", file=sys.stderr, flush=True)
                stop.wait(0.5)
        # worker：在后台按队列顺序处理事件，让 HTTP 接收端快速回复。

        with HTTPServer((args.host, args.port), _serve_handler(database, repository, password.encode("utf-8"))) as server:
            Thread(target=worker, daemon=True).start()
            print(f"Gitee Webhook 正在监听 http://{args.host}:{server.server_port}{WEBHOOK_PATH}", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                stop.set()
    except (OSError, sqlite3.Error, InputError) as exc:
        print(f"Webhook 启动失败，{exc}", file=sys.stderr)
        return 2
    return 0
# main：使用本地配置启动 HTTP 接收端与一个评审工作线程。


if __name__ == "__main__":
    raise SystemExit(main())
