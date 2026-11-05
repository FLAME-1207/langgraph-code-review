"""验证固定提交全文、规则版本、增删文件及不支持输入的明确失败。"""

from pathlib import Path
import subprocess
import tempfile
import unittest

from code_review.context import collect_context
from code_review.git_input import InputError, prepare_review
from demo_fixture import BASE_SOURCE, RULES, create_demo


class ContextTests(unittest.TestCase):
    def setUp(self) -> None:
        """创建独立受控仓库。"""
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self._repo = Path(self._temp.name) / "demo"
        create_demo(self._repo)
    # setUp: 创建独立受控仓库。

    def _git(self, *args: str) -> None:
        """提交测试变更，禁止签名和外部提交钩子。"""
        subprocess.run([
            "git", "-C", str(self._repo),
            "-c", "user.name=Context Test", "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgsign=false",
            "-c", f"core.hooksPath={self._repo / 'empty-template'}", *args,
        ], capture_output=True, check=True)
    # _git: 提交测试变更，禁止签名和外部提交钩子。

    def test_frozen_sources_and_rules_ignore_worktree_and_tag_moves(self) -> None:
        """修改工作区和移动标签后，之前准备的快照仍读取原提交。"""
        snapshot = prepare_review(self._repo, "base", "buggy", "边界检查")
        (self._repo / "read_value.cpp").write_text("DIRTY SOURCE", encoding="utf-8")
        (self._repo / "REVIEW.md").write_text("DIRTY RULES", encoding="utf-8")
        self._git("tag", "-f", "buggy", "fixed")
        context = collect_context(snapshot)
        source = context["source_context"][0]
        # Windows 样例可能使用 CRLF；代码含义与行边界相同。
        self.assertEqual(source["base_content"].replace("\r\n", "\n"), BASE_SOURCE)
        self.assertIn("index > values.size()", source["head_content"])
        self.assertEqual(context["review_rules"]["content"].replace("\r\n", "\n"), RULES)
        self.assertEqual(context["review_rules"]["commit_sha"], snapshot["base_sha"])
        self.assertEqual(context["status"], "context_ready")
    # test_frozen_sources_and_rules_ignore_worktree_and_tag_moves: 修改工作区和移动标签后，之前准备的快照仍读取原提交。

    def test_rules_are_from_base_when_head_changes_rules(self) -> None:
        """本次规则变更可被审查，但不立刻替换本次采用的基线规则。"""
        (self._repo / "REVIEW.md").write_text("NEW RULES\n", encoding="utf-8")
        self._git("add", "REVIEW.md")
        self._git("commit", "-m", "Change rules")
        context = collect_context(prepare_review(self._repo, "base", "HEAD", "调整规则"))
        self.assertIn("read_value", context["review_rules"]["content"])
        rules_file = next(item for item in context["source_context"] if item["path"] == "REVIEW.md")
        self.assertIn("NEW RULES", rules_file["head_content"])
    # test_rules_are_from_base_when_head_changes_rules: 本次规则变更可被审查，但不立刻替换本次采用的基线规则。

    def test_added_and_deleted_files(self) -> None:
        """新增文件的旧内容、删除文件的新内容明确为 None。"""
        (self._repo / "extra.hpp").write_text("// extra\n", encoding="utf-8")
        (self._repo / "read_value.cpp").unlink()
        self._git("add", "-A")
        self._git("commit", "-m", "Add header and remove source")
        context = collect_context(prepare_review(self._repo, "clean", "HEAD", "调整文件"))
        files = {item["path"]: item for item in context["source_context"]}
        self.assertIsNone(files["extra.hpp"]["base_content"])
        self.assertIsNone(files["read_value.cpp"]["head_content"])
    # test_added_and_deleted_files: 新增文件的旧内容、删除文件的新内容明确为 None。

    def test_binary_and_large_sources_fail(self) -> None:
        """二进制文件及超限源码不能被静默当作完整上下文。"""
        for content in (b"binary\0data", b"x" * (96 * 1024 + 1)):
            with self.subTest(size=len(content)):
                (self._repo / "read_value.cpp").write_bytes(content)
                self._git("add", "read_value.cpp")
                self._git("commit", "-m", "Unsupported source")
                with self.assertRaises(InputError):
                    collect_context(prepare_review(self._repo, "base", "HEAD", "检查"))
    # test_binary_and_large_sources_fail: 二进制文件及超限源码不能被静默当作完整上下文。

    def test_unsupported_file_and_missing_rules_fail(self) -> None:
        """未覆盖文件类型和缺失基线规则必须显式失败。"""
        (self._repo / "note.txt").write_text("note", encoding="utf-8")
        self._git("add", "note.txt")
        self._git("commit", "-m", "Add unsupported file")
        with self.assertRaises(InputError):
            collect_context(prepare_review(self._repo, "clean", "HEAD", "检查"))
        (self._repo / "REVIEW.md").unlink()
        self._git("add", "-A")
        self._git("commit", "-m", "Remove rules")
        with self.assertRaises(InputError):
            collect_context(prepare_review(self._repo, "HEAD", "base", "检查"))
    # test_unsupported_file_and_missing_rules_fail: 未覆盖文件类型和缺失基线规则必须显式失败。

    def test_no_changes_needs_no_context(self) -> None:
        """无差异保留 no_changes，不收集源码或规则。"""
        context = collect_context(prepare_review(self._repo, "base", "base", "检查"))
        self.assertEqual(context["status"], "no_changes")
        self.assertEqual(context["source_context"], [])
        self.assertIsNone(context["review_rules"])
    # test_no_changes_needs_no_context: 无差异保留 no_changes，不收集源码或规则。


if __name__ == "__main__":
    unittest.main()
