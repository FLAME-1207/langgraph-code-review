"""验证 Webhook 接收、版本绑定和评论发布边界。"""

from http.client import HTTPConnection
from http.server import HTTPServer
import json
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from unittest.mock import MagicMock, Mock, patch

from code_review.gitee_pr import post_pr_comment
from code_review.gitee_webhook import (_claim, _database, _enqueue, _init_queue, _process_job,
                                      _serve_handler, WEBHOOK_PATH)
from code_review.git_input import InputError, resolve_commit
from contract_fixture import CHANGE_INTENT, create_contract_demo
from test_parallel_review import CANDIDATE, build_review_graph, response
from test_review_pipeline import LABEL_EVIDENCE, vote_response


REPOSITORY = "example/contract"
OPTIONS = {"security": False, "checks_profile": None, "checks_config": None}


class GiteeWebhookTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self._root = Path(temporary.name)
        self._queue = self._root / "jobs.sqlite3"
        _init_queue(self._queue)
        self._job = {"repository": REPOSITORY, "number": 7, "head_sha": "b" * 40,
                     "target_sha": "a" * 40, "target_ref": "main"}
    # setUp：为每项测试创建独立任务库和固定 PR 版本。

    def test_http_checks_password_and_deduplicates_versions(self) -> None:
        payload = {
            "password": "offline-password", "hook_name": "pull_request", "action": "open",
            "pull_request": {"number": 7, "target_branch": "main",
                             "base": {"last_commit": {"sha": "a" * 40}}, "head": {"last_commit": {"sha": "b" * 40}}},
            "repo": {"path_with_namespace": REPOSITORY},
        }
        with HTTPServer(("127.0.0.1", 0), _serve_handler(self._queue, REPOSITORY, b"offline-password")) as server:
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()

            def deliver(event, *, ping=False):
                connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                headers = {"Content-Type": "application/json"}
                if ping:
                    headers["X-Gitee-Ping"] = "true"
                try:
                    connection.request("POST", WEBHOOK_PATH, json.dumps(event), headers)
                    reply = connection.getresponse()
                    return reply.status, json.loads(reply.read())
                finally:
                    connection.close()
            # deliver：通过真实 HTTP 请求提交事件并解析接收状态。

            try:
                sample = {**payload, "hook_name": "merge_request_hooks",
                          "repo": {"path_with_namespace": "oschina/git-osc"}}
                self.assertEqual(deliver({**sample, "password": "wrong"}, ping=True)[0], 403)
                self.assertEqual(deliver(sample, ping=True), (200, {"status": "ping"}))
                self.assertEqual(deliver(payload, ping=True), (200, {"status": "ping"}))
                self.assertIsNone(_claim(self._queue))
                self.assertEqual(deliver({**payload, "password": "wrong"})[0], 403)
                self.assertEqual(deliver({**payload, "repo": {"path_with_namespace": "other/repo"}})[0], 400)
                self.assertEqual(deliver({**payload, "action": "merge"}), (200, {"status": "ignored"}))
                code, original = deliver(payload)
                self.assertEqual(code, 202)
                self.assertEqual(deliver({**payload, "action": "update"}), (202, original))
                documented = {
                    "hook_name": "merge_request_hooks", "password": "offline-password",
                    "pull_request": {"number": 7, "state": "open", "head": {"sha": "b" * 40},
                                     "base": {"ref": "main", "sha": "a" * 40, "repo": {
                                         "full_name": "示例组织/展示仓库名", "path_with_namespace": REPOSITORY,
                                     }}},
                }
                self.assertEqual(deliver(documented), (202, original))
                self.assertEqual(deliver({**documented, "action": "update"}), (202, original))
                closed = {**documented["pull_request"], "state": "closed"}
                self.assertEqual(deliver({**documented, "pull_request": closed}), (200, {"status": "ignored"}))
                job = _claim(self._queue)
                self.assertEqual(job["head_sha"], "b" * 40)
                self.assertIsNone(_claim(self._queue))
                self.assertEqual(deliver(payload)[1], {"job_id": job["id"], "status": "running"})
                with _database(self._queue) as db:
                    db.execute("UPDATE jobs SET status='superseded' WHERE id=?", (job["id"],))
                self.assertEqual(deliver(payload), (202, original))
                self.assertEqual(_claim(self._queue)["id"], job["id"])
            finally:
                server.shutdown()
                worker.join()
    # test_http_checks_password_and_deduplicates_versions：验证认证、测试投递、事件过滤和跨格式去重。

    def test_stale_event_never_starts_review_and_later_head_skips_comment(self) -> None:
        _enqueue(self._queue, self._job)
        job = _claim(self._queue)
        pr = {**self._job, "state": "open"}
        newer = {**pr, "head_sha": "c" * 40}
        with patch("code_review.gitee_webhook.load_gitee_pr", return_value=(str(self._root), newer, "调整标签")), \
                patch("code_review.gitee_webhook._run_review") as review, \
                patch("code_review.gitee_webhook.run_contract_ci") as ci:
            _process_job(self._queue, self._root, str(self._root), job, OPTIONS, True, publish_contract_ci=True)
        review.assert_not_called()
        ci.assert_not_called()

        report = {"gitee_pr": newer, "review_gate": {"status": "passed", "head_sha": newer["head_sha"], "blockers": []},
                  "review_id": "run",
                  "checks": {"build": "passed", "tests": "passed"}, "findings": [], "uncertain_findings": [],
                  "report_paths": {"json": str(self._root / "review.json")}}
        _enqueue(self._queue, {**self._job, "head_sha": "c" * 40})
        updated = _claim(self._queue)
        snapshots = [(str(self._root), newer, "调整标签"), (str(self._root), {**newer, "state": "closed"}, "调整标签")]
        with patch("code_review.gitee_webhook.load_gitee_pr", side_effect=snapshots), \
                patch("code_review.gitee_webhook._run_review", return_value=report), \
                patch("code_review.gitee_webhook.post_pr_comment") as post:
            _process_job(self._queue, self._root, str(self._root), updated, OPTIONS, True)
        post.assert_not_called()
        self.assertEqual(_enqueue(self._queue, self._job)["status"], "superseded")
        with _database(self._queue) as db:
            saved = db.execute("SELECT status, report_path FROM jobs WHERE id=?", (updated["id"],)).fetchone()
        self.assertEqual(tuple(saved), ("superseded", report["report_paths"]["json"]))
    # test_stale_event_never_starts_review_and_later_head_skips_comment：验证过期事件与过期结果的两道版本校验。

    def test_old_event_target_uses_api_version_and_deduplicates(self) -> None:
        pr = {**self._job, "target_sha": "c" * 40, "state": "open", "head_repository": REPOSITORY}
        report = {"gitee_pr": pr, "review_gate": {"status": "passed", "head_sha": pr["head_sha"], "blockers": []},
                  "review_id": "run", "checks": {"build": "passed", "tests": "passed"},
                  "findings": [], "uncertain_findings": [],
                  "report_paths": {"json": str(self._root / "review.json")}}
        ci_result = {"conclusion": "success", "publication": {"status": "published", "check_run_id": 41},
                     "report_path": "contract-ci.json"}
        event = _enqueue(self._queue, self._job)
        with patch("code_review.gitee_webhook.load_gitee_pr", return_value=(str(self._root), pr, "调整标签")), \
                patch("code_review.gitee_webhook.run_contract_ci", return_value=ci_result) as ci, \
                patch("code_review.gitee_webhook._run_review", return_value=report) as review, \
                patch("code_review.gitee_webhook.post_pr_comment", return_value=71) as comment:
            _process_job(self._queue, self._root, str(self._root), _claim(self._queue), OPTIONS, True,
                         publish_contract_ci=True)
            ci.assert_not_called()
            current = _enqueue(self._queue, pr)
            self.assertEqual(current["status"], "queued")
            another_old_event = _enqueue(self._queue, {**self._job, "target_sha": "d" * 40})
            for expected in (current, another_old_event):
                claimed = _claim(self._queue)
                self.assertEqual(claimed["id"], expected["job_id"])
                _process_job(self._queue, self._root, str(self._root), claimed, OPTIONS, True, publish_contract_ci=True)
            self.assertIsNone(_claim(self._queue))
        ci.assert_called_once()
        review.assert_called_once()
        comment.assert_called_once()
        self.assertEqual(ci.call_args.args[1]["head_sha"], self._job["head_sha"])
        self.assertEqual(review.call_args.args[1]["target_sha"], pr["target_sha"])
        self.assertEqual(_enqueue(self._queue, self._job, retry_legacy_skip=True),
                         {"job_id": event["job_id"], "status": "superseded"})
        self.assertEqual(_enqueue(self._queue, pr)["status"], "published")
    # test_old_event_target_uses_api_version_and_deduplicates：旧目标提交映射到当前版本的唯一任务。

    def test_fork_cannot_run_webhook_local_checks(self) -> None:
        _enqueue(self._queue, self._job)
        pr = {**self._job, "state": "open", "head_repository": "other/contract"}
        with patch("code_review.gitee_webhook.load_gitee_pr", return_value=(str(self._root), pr, "调整标签")), \
                patch("code_review.gitee_webhook._run_review") as review:
            _process_job(self._queue, self._root, str(self._root), _claim(self._queue),
                         {**OPTIONS, "checks_profile": "contract"}, False)
        review.assert_not_called()
        self.assertEqual(_enqueue(self._queue, self._job)["status"], "failed")
    # test_fork_cannot_run_webhook_local_checks：确认跨 Fork 代码不会由 Webhook 启动本机执行。

    def test_optional_ci_before_review_keeps_failures_independent(self) -> None:
        _enqueue(self._queue, self._job)
        pr = {**self._job, "state": "open", "head_repository": REPOSITORY}
        actions = Mock()
        actions.publish_ci.return_value = {
            "conclusion": "success", "publication": {"status": "publish_failed", "error": "Gitee API 拒绝写入"},
            "report_path": "contract-ci.json",
        }
        actions.review.side_effect = InputError("模型请求失败")
        with patch("code_review.gitee_webhook.load_gitee_pr", return_value=(str(self._root), pr, "调整标签")), \
                patch("code_review.gitee_webhook.run_contract_ci", actions.publish_ci), \
                patch("code_review.gitee_webhook._run_review", actions.review):
            _process_job(self._queue, self._root, str(self._root), _claim(self._queue), OPTIONS, False,
                         publish_contract_ci=True)
        self.assertEqual([call[0] for call in actions.mock_calls], ["publish_ci", "review"])
        self.assertEqual(actions.publish_ci.call_args.args[1]["head_sha"], self._job["head_sha"])
        self.assertEqual(_enqueue(self._queue, self._job)["status"], "failed")
    # test_optional_ci_before_review_keeps_failures_independent：先处理 CI，发布错误不会跳过模型评审。

    def test_comment_request_uses_gitee_api(self) -> None:
        endpoint = "https://gitee.com/api/v5/repos/example/contract/pulls/7/comments"
        reply = MagicMock()
        reply.__enter__.return_value.geturl.return_value = endpoint
        reply.__enter__.return_value.read.return_value = b'{"id":123}'
        with patch.dict("os.environ", {"GITEE_TOKEN": "offline-token"}), \
                patch("code_review.gitee_pr.urlopen", return_value=reply) as send:
            self.assertEqual(post_pr_comment(self._job, "固定版本的评审摘要"), 123)
        request = send.call_args.args[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.full_url, endpoint)
        self.assertEqual(json.loads(request.data), {"body": "固定版本的评审摘要", "access_token": "offline-token"})
    # test_comment_request_uses_gitee_api：核对评论 POST 的路径、正文和评论编号。

    @unittest.skipIf(build_review_graph is None, "需要项目虚拟环境中的图和模型依赖")
    def test_worker_reuses_old_report_for_new_commit(self) -> None:
        from code_review.incremental import PROMPT

        repo = self._root / "contract"
        create_contract_demo(repo)
        base = resolve_commit(repo, "plain-base")
        target = {**self._job, "target_sha": base}
        first = {**target, "head_sha": resolve_commit(repo, "plain-head")}
        second = {**target, "head_sha": resolve_commit(repo, "guarded-head")}
        metadata = {"state": "open", "merge_base_sha": base, "url": "https://gitee.com/example/contract/pulls/7"}

        def complete(messages, tools=None):
            system = messages[0]["content"]
            if system.startswith(PROMPT):
                return vote_response("rejected", [
                    {"version": "head", "path": "caller.cpp", "start_line": 8, "end_line": 9,
                     "quote": "    if (label == nullptr) {\n        return 0;"},
                ], reason="调用方已判空")
            if "本工作者的审查侧重点" in system:
                material = json.loads(messages[1]["content"])
                return response(findings=[CANDIDATE] if material["head_sha"] == first["head_sha"] else [])
            if tools:
                return vote_response("confirmed", [LABEL_EVIDENCE])
            return {**response(), "raw_response": '{"queries":[],"reason":"现有材料足够"}'}
        # complete：用离线响应控制两轮发现与复查，真实 Git 校验旧候选和新证据。

        client = Mock(model_name="offline", complete=Mock(side_effect=complete))
        with patch("code_review.__main__._make_model_client", return_value=client), \
                patch("code_review.gitee_webhook.post_pr_comment", return_value=71) as publish:
            for event in (first, second):
                _enqueue(self._queue, event)
                job = _claim(self._queue)
                with patch("code_review.gitee_webhook.load_gitee_pr",
                           return_value=(str(repo), {**event, **metadata}, CHANGE_INTENT)):
                    _process_job(self._queue, self._root, str(repo), job, OPTIONS, True)
                self.assertEqual(_enqueue(self._queue, event)["status"], "published")
                self.assertIsNone(_claim(self._queue))
            self.assertEqual(publish.call_count, 2)
            self.assertIn(second["head_sha"], publish.call_args.args[1])
            self.assertIn("旧问题已解决 1/1 条", publish.call_args.args[1])
        with _database(self._queue) as db:
            rows = db.execute("SELECT report_path, comment_id FROM jobs ORDER BY id").fetchall()
        old, new = [json.loads(Path(row["report_path"]).read_text(encoding="utf-8")) for row in rows]
        self.assertEqual(old["review_gate"]["status"], "blocked")
        self.assertEqual(new["review_gate"]["status"], "passed")
        self.assertEqual(new["incremental_review"]["source_review_id"], old["review_id"])
        self.assertEqual(new["incremental_review"]["issues"][0]["outcome"], "resolved")
        self.assertEqual([row["comment_id"] for row in rows], [71, 71])
    # test_worker_reuses_old_report_for_new_commit：验证后台自动找旧报告，按版本复审并每轮发布一次。

    def test_failed_publication_preserves_report_and_is_not_requeued(self) -> None:
        _enqueue(self._queue, self._job)
        pr = {**self._job, "state": "open"}
        report = {"gitee_pr": pr, "review_gate": {"status": "passed", "head_sha": pr["head_sha"], "blockers": []},
                  "review_id": "run",
                  "checks": {"build": "passed", "tests": "passed"}, "findings": [], "uncertain_findings": [],
                  "report_paths": {"json": str(self._root / "review.json")}}
        with patch("code_review.gitee_webhook.load_gitee_pr", return_value=(str(self._root), pr, "调整标签")), \
                patch("code_review.gitee_webhook._run_review", return_value=report), \
                patch("code_review.gitee_webhook.post_pr_comment", side_effect=InputError("Gitee 响应超时")):
            _process_job(self._queue, self._root, str(self._root), _claim(self._queue), OPTIONS, True)
        self.assertEqual(_enqueue(self._queue, self._job)["status"], "publish_failed")
        self.assertIsNone(_claim(self._queue))
        with _database(self._queue) as db:
            saved = db.execute("SELECT report_path, error FROM jobs").fetchone()
        self.assertEqual(tuple(saved), (report["report_paths"]["json"], "Gitee 响应超时"))
    # test_failed_publication_preserves_report_and_is_not_requeued：发布失败保留本地报告，重发事件不会重复发评论。
