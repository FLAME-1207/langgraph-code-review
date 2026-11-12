"""用真实 Git 和检查命令验证 Gitee PR 合并预检。"""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from code_review.__main__ import main
from code_review.checks import load_check_config, run_configured_checks


class MergePreflightTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self._root = Path(temporary.name).resolve()
        self._repo = self._root / "repo"
        self._repo.mkdir()
        self._git("init", "--template=")
        self._git("remote", "add", "origin", "https://gitee.com/example/preflight.git")
        for name in ("source", "target"):
            (self._repo / f"{name}.txt").write_text("base\n", encoding="utf-8")
        self._git("add", "--", "source.txt", "target.txt")
        self._git("commit", "-m", "Set up shared base")
        self._base = self._git("rev-parse", "HEAD")
    # setUp：创建独立仓库和两条可分别演化的源码输入。

    def _git(self, *args: str) -> str:
        return subprocess.run([
            "git", "-C", str(self._repo), "-c", "user.name=Merge Test", "-c", "user.email=merge@example.invalid",
            "-c", "commit.gpgsign=false", *args,
        ], check=True, capture_output=True).stdout.decode("utf-8").strip()
    # _git：对临时仓库执行真实 Git 命令并读取输出。

    def _commit(self, branch: str, parent: str, filename: str, value: str) -> str:
        self._git("checkout", "-B", branch, parent)
        (self._repo / filename).write_text(value + "\n", encoding="utf-8")
        self._git("add", "--", filename)
        self._git("commit", "-m", f"Change {filename} to {value}")
        return self._git("rev-parse", "HEAD")
    # _commit：在指定父提交上创建一个分支版本。

    def _checks(self, build: str, tests: str = "print('tests passed')") -> str:
        path = self._root / "checks.json"
        path.write_text(json.dumps({"build": [[sys.executable, "-c", build]],
                                    "tests": [[sys.executable, "-c", tests]]}), encoding="utf-8")
        return str(path)
    # _checks：生成可跨平台执行的真实构建和测试命令。

    def _payload(self, target: str, source: str, state: str = "open") -> dict:
        return {"number": 3, "title": "变更组合版本", "state": state,
                "base": {"ref": "target", "sha": target, "repo": {"full_name": "example/preflight"}},
                "head": {"ref": "source", "sha": source, "repo": {"full_name": "example/preflight"}}}
    # _payload：用指定版本构造 Gitee API 的 PR 元数据。

    def _invoke(self, original: dict, config: str, *, latest: dict | None = None) -> tuple[int, dict, int]:
        argv = ["code_review", "--repo", str(self._repo), "--gitee-pr", "3", "--merge-preflight",
                "--checks-config", config, "--reports-dir", str(self._root / "reports")]
        output = io.StringIO()
        with patch("sys.argv", argv), patch("code_review.gitee_pr._read_pr", side_effect=[original, latest or original]) as api, \
                patch("code_review.__main__._make_model_client", side_effect=AssertionError("预检无需模型")), \
                redirect_stdout(output), redirect_stderr(io.StringIO()):
            code = main()
        report = json.loads(output.getvalue())
        self.assertEqual(json.loads(Path(report["report_paths"]["json"]).read_text(encoding="utf-8")), report)
        return code, report, api.call_count
    # _invoke：走真实 CLI、Git 与检查命令，只替换 Gitee API 响应。

    def test_clean_merge_checks_both_changes_on_the_same_preview(self) -> None:
        target = self._commit("target", self._base, "target.txt", "target-new")
        source = self._commit("source", self._base, "source.txt", "source-new")
        (self._repo / "source.txt").write_text("dirty\n", encoding="utf-8")
        config = self._checks("from pathlib import Path; assert Path('source.txt').read_text().strip() == 'source-new' "
                              "and Path('target.txt').read_text().strip() == 'target-new'")
        code, result, calls = self._invoke(self._payload(target, source), config)
        self.assertEqual((code, calls, result["status"]), (0, 2, "passed"))
        preview = result["merge_preview"]
        head = preview["commit_sha"]
        self.assertEqual(self._git("show", "-s", "--format=%P", head).split(), [target, source])
        self.assertEqual(self._git("rev-parse", preview["local_ref"]), head)
        self.assertEqual(self._git("rev-parse", f"{head}^{{tree}}"), preview["tree_sha"])
        self.assertEqual(result["merge_gate"], {"status": "passed", "source_sha": source, "target_sha": target,
                                                "preview_sha": head, "blockers": []})
        self.assertEqual({item["head_sha"] for item in result["check_results"].values()}, {head})
        self.assertEqual(self._git("rev-parse", "target"), target)
        self.assertEqual(self._git("rev-parse", "HEAD"), source)
        self.assertEqual((self._repo / "source.txt").read_text(encoding="utf-8"), "dirty\n")
        self.assertEqual(self._git("worktree", "list", "--porcelain").count("worktree "), 1)
    # test_clean_merge_checks_both_changes_on_the_same_preview：核对组合内容、父提交、检查哈希和工作区隔离。

    def test_branches_pass_alone_but_combined_build_is_blocked(self) -> None:
        target = self._commit("target", self._base, "target.txt", "incompatible")
        source = self._commit("source", self._base, "source.txt", "incompatible")
        config = self._checks("from pathlib import Path; assert not all(Path(name).read_text().strip() == 'incompatible' "
                              "for name in ('source.txt', 'target.txt')), 'combined versions incompatible'")
        for head in (target, source):
            individual = run_configured_checks({"repo": str(self._repo), "head_sha": head}, config=load_check_config(config))
            self.assertEqual(individual["check_gate"]["status"], "passed")
        code, result, _ = self._invoke(self._payload(target, source), config)
        self.assertEqual((code, result["status"], result["merge_preview"]["status"]), (3, "blocked", "merged"))
        self.assertEqual(result["checks"], {"build": "failed", "tests": "not_run"})
        self.assertIn("combined versions incompatible", result["check_results"]["build"]["output"])
    # test_branches_pass_alone_but_combined_build_is_blocked：验证两边单独通过无法替代组合版本检查。

    def test_conflicting_merge_reports_files_and_skips_checks(self) -> None:
        target = self._commit("target", self._base, "source.txt", "target-edit")
        source = self._commit("source", self._base, "source.txt", "source-edit")
        code, result, calls = self._invoke(self._payload(target, source), self._checks("raise AssertionError()"))
        self.assertEqual((code, calls), (3, 1))
        self.assertEqual(result["merge_preview"], {"status": "conflict", "conflicting_files": ["source.txt"]})
        self.assertEqual(result["checks"], {"build": "not_run", "tests": "not_run"})
        self.assertIsNone(result["merge_gate"]["preview_sha"])
        self.assertEqual(self._git("worktree", "list", "--porcelain").count("worktree "), 1)
    # test_conflicting_merge_reports_files_and_skips_checks：保留冲突文件并清理临时工作区。

    def test_successful_checks_are_stale_when_target_advances(self) -> None:
        target = self._commit("target", self._base, "target.txt", "target-v1")
        source = self._commit("source", self._base, "source.txt", "source-new")
        newer = self._commit("target", target, "target.txt", "target-v2")
        code, result, calls = self._invoke(self._payload(target, source), self._checks("print('build passed')"),
                                          latest=self._payload(newer, source))
        self.assertEqual((code, calls, result["status"]), (3, 2, "blocked"))
        self.assertEqual(result["checks"], {"build": "passed", "tests": "passed"})
        self.assertEqual(result["version_check"], {"status": "changed", "changed": {
            "target_sha": {"checked": target, "current": newer},
        }})
    # test_successful_checks_are_stale_when_target_advances：版本变化后旧组合的通过结果失效。

    def test_source_already_in_target_uses_target_tree(self) -> None:
        source = self._commit("source", self._base, "source.txt", "source-new")
        target = self._commit("target", source, "target.txt", "target-new")
        code, result, _ = self._invoke(self._payload(target, source), self._checks("print('build passed')"))
        self.assertEqual((code, result["merge_preview"]["status"]), (0, "already_up_to_date"))
        self.assertEqual(result["merge_preview"]["commit_sha"], target)
        self.assertEqual(result["check_gate"]["head_sha"], target)
    # test_source_already_in_target_uses_target_tree：目标已包含源提交时直接检查目标树。
