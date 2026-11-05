"""验证真实 Git 读取与工作区隔离，不模拟 Git 结果。"""

from pathlib import Path
import tempfile
import unittest

from code_review.git_input import InputError, prepare_review
from demo_fixture import create_demo


class GitInputTests(unittest.TestCase):
    def setUp(self) -> None:
        """为每项测试建立独立的小型 Git 仓库。"""
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self._repo = Path(self._temp.name) / "repo with spaces"
        create_demo(self._repo)
    # setUp: 为每项测试建立独立的小型 Git 仓库。

    def test_frozen_commits_ignore_dirty_worktree(self) -> None:
        """工作区被修改后，base→buggy 的材料仍对应指定提交。"""
        first = prepare_review(self._repo, "base", "buggy", "检查边界")
        (self._repo / "read_value.cpp").write_text("WORKTREE_ONLY\n", encoding="utf-8")
        second = prepare_review(self._repo, "base", "buggy", "检查边界")
        self.assertEqual(first, second)
        self.assertIn("+    if (index > values.size())", second["diff"])
        self.assertNotIn("WORKTREE_ONLY", second["diff"])
        self.assertEqual(second["changed_files"], [{"status": "M", "path": "read_value.cpp"}])
        self.assertEqual(second["status"], "prepared")
        self.assertEqual(len(second["head_sha"]), 40)
    # test_frozen_commits_ignore_dirty_worktree: 工作区被修改后，base→buggy 的材料仍对应指定提交。

    def test_fix_and_clean_changes(self) -> None:
        """读取修复与纯注释变更的实际内容。"""
        fix = prepare_review(self._repo, "buggy", "fixed", "修复边界")
        self.assertIn("+    if (index >= values.size())", fix["diff"])
        clean = prepare_review(self._repo, "fixed", "clean", "改善注释")
        added = [line for line in clean["diff"].splitlines() if line.startswith("+") and not line.startswith("+++")]
        self.assertEqual(len(added), 1)
        self.assertIn("// read_value", added[0])
    # test_fix_and_clean_changes: 读取修复与纯注释变更的实际内容。

    def test_empty_diff(self) -> None:
        """同版本或相同内容的两个提交都可得到无差异结果。"""
        for head in ("base", "fixed"):
            snapshot = prepare_review(self._repo, "base", head, "检查")
            self.assertEqual(snapshot["status"], "no_changes")
            self.assertEqual(snapshot["diff"], "")
            self.assertEqual(snapshot["changed_files"], [])
    # test_empty_diff: 同版本或相同内容的两个提交都可得到无差异结果。

    def test_bad_revision_and_repo(self) -> None:
        """非法提交、选项形态输入和无效目录必须显式失败。"""
        for revision in ("missing", "--help", ""):
            with self.subTest(revision=revision), self.assertRaises(InputError):
                prepare_review(self._repo, "base", revision, "检查")
        with self.assertRaises(InputError):
            prepare_review(self._repo / "missing", "base", "buggy", "检查")
        with self.assertRaises(InputError):
            prepare_review(self._repo, "base", "buggy", " ")
    # test_bad_revision_and_repo: 非法提交、选项形态输入和无效目录必须显式失败。

    def test_demo_refuses_overwrite(self) -> None:
        """重复创建不会覆盖现有样例。"""
        with self.assertRaises(FileExistsError):
            create_demo(self._repo)
    # test_demo_refuses_overwrite: 重复创建不会覆盖现有样例。


if __name__ == "__main__":
    unittest.main()
