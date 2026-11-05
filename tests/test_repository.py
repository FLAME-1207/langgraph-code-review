"""只读仓库工具测试：真实 Git，包含未修改调用方，无模型。"""

from pathlib import Path
import subprocess
import tempfile
import unittest

from code_review.git_input import InputError, prepare_review
from code_review.repository import RepositoryReader
from demo_fixture import BASE_SOURCE, create_demo


CALLER = """#include <cstddef>
#include <vector>
bool read_value(const std::vector<int>&, std::size_t, int&);

bool fetch_first(const std::vector<int>& values, int& out)
{
    return read_value(values, 0, out);
} // fetch_first：尝试读取首个元素，返回读取结果。
"""


class RepositoryTests(unittest.TestCase):
    def setUp(self) -> None:
        """准备两个固定版本，调用方在两版之间保持不变。"""
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self._repo = Path(self._temp.name) / "repo with spaces"
        create_demo(self._repo)
        (self._repo / "caller.cpp").write_text(CALLER, encoding="utf-8")
        self._git("add", "caller.cpp")
        self._git("commit", "-m", "Add unchanged caller")
        self._git("tag", "context-base")
        (self._repo / "read_value.cpp").write_text(BASE_SOURCE.replace("index >=", "index >"), encoding="utf-8")
        self._git("add", "read_value.cpp")
        self._git("commit", "-m", "Change callee boundary")
        self._git("tag", "context-head")
        self._snapshot = prepare_review(self._repo, "context-base", "context-head", "跨文件查询")
        self._reader = RepositoryReader(self._snapshot)
    # setUp：创建真实跨文件样例并冻结版本，不调用模型或编译器。

    def _git(self, *args: str) -> None:
        """执行测试仓库命令，禁用提交签名和钩子。"""
        subprocess.run([
            "git", "-C", str(self._repo), "-c", "user.name=Repository Test",
            "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false",
            "-c", f"core.hooksPath={self._repo / 'empty-template'}", *args,
        ], check=True, capture_output=True)
    # _git：为受控测试提交版本，避免继承外部提交钩子。

    def test_search_finds_unchanged_caller_with_code(self) -> None:
        """检索范围超出变更文件，搜索直接返回代码与行号。"""
        self.assertEqual([item["path"] for item in self._snapshot["changed_files"]], ["read_value.cpp"])
        result = self._reader.search_code("read_value")
        callers = [hit for hit in result["hits"] if hit["path"] == "caller.cpp"]
        self.assertTrue(callers)
        self.assertTrue(any("return read_value" in line["text"] for hit in callers for line in hit["lines"]))
        self.assertEqual(result["commit_sha"], self._snapshot["head_sha"])
    # test_search_finds_unchanged_caller_with_code：证明工具可找到未修改调用方，并非只给文件名。

    def test_read_base_and_head(self) -> None:
        """相同文件位置可以按固定版本对照读取。"""
        old = self._reader.read_code("read_value.cpp", 6, 6, "base")
        new = self._reader.read_code("read_value.cpp", 6, 6)
        self.assertIn("index >=", old["lines"][0]["text"])
        self.assertIn("index >", new["lines"][0]["text"])
        self.assertEqual(new["start_line"], 6)
        self.assertEqual(new["commit_sha"], self._snapshot["head_sha"])
    # test_read_base_and_head：验证读取片段的版本来源和行号。

    def test_dirty_worktree_and_moved_tag_do_not_change_results(self) -> None:
        """工具构造后改工作区和标签，仍读取冻结的提交。"""
        before = self._reader.search_code("read_value")
        (self._repo / "caller.cpp").write_text("DIRTY", encoding="utf-8")
        self._git("tag", "-f", "context-head", "context-base")
        self.assertEqual(self._reader.search_code("read_value"), before)
        self.assertNotIn("DIRTY", str(self._reader.read_code("caller.cpp")))
    # test_dirty_worktree_and_moved_tag_do_not_change_results：验证查询不随工作区或标签漂移。

    def test_no_matches_is_not_git_failure(self) -> None:
        """无命中是正常空结果，不是查询错误。"""
        result = self._reader.search_code("SYMBOL_NOT_PRESENT")
        self.assertEqual(result["hits"], [])
        self.assertFalse(result["truncated"])
    # test_no_matches_is_not_git_failure：区分 Git grep 的无命中与执行失败。

    def test_hit_limit_is_visible(self) -> None:
        """超过返回命中预算时显式标记截断。"""
        result = self._reader.search_code("read_value", max_hits=1)
        self.assertEqual(len(result["hits"]), 1)
        self.assertTrue(result["truncated"])
    # test_hit_limit_is_visible：验证命中限制不会被伪装为搜索完整。

    def test_invalid_paths_versions_and_ranges(self) -> None:
        """拒绝越界路径、未知版本、不支持文件和过大读取范围。"""
        for path in ("../caller.cpp", "/caller.cpp", "C:/caller.cpp", "missing.cpp", "README.txt"):
            with self.subTest(path=path), self.assertRaises(InputError):
                self._reader.read_code(path)
        for start, end in ((0, 1), (3, 2), (1, 121), (True, 2), (999, 999)):
            with self.subTest(start=start, end=end), self.assertRaises(InputError):
                self._reader.read_code("caller.cpp", start, end)
        with self.assertRaises(InputError):
            self._reader.search_code("read_value", "WORKTREE")
    # test_invalid_paths_versions_and_ranges：验证版本、路径与读取预算约束。

    def test_invalid_queries_and_head_boundaries(self) -> None:
        """拒绝异常查询，文件尾部返回实际范围。"""
        for query in ("", "\n", "x" * 161):
            with self.subTest(query=query), self.assertRaises(InputError):
                self._reader.search_code(query)
        result = self._reader.read_code("caller.cpp", 1, 80)
        self.assertEqual(result["end_line"], len(CALLER.splitlines()))
        self.assertEqual(result["lines"][-1]["line"], result["end_line"])
    # test_invalid_queries_and_head_boundaries：验证查询预算和实际读取范围。

    def test_single_long_line_cannot_bypass_output_budget(self) -> None:
        """单行源码很长时，即使只读一行也必须受字节预算约束。"""
        (self._repo / "caller.cpp").write_text("// read_value " + "x" * 20000, encoding="utf-8")
        self._git("add", "caller.cpp")
        self._git("commit", "-m", "Long source line")
        reader = RepositoryReader(prepare_review(self._repo, "context-base", "HEAD", "预算验证"))
        with self.assertRaisesRegex(InputError, "16 KiB"):
            reader.read_code("caller.cpp", 1, 1)
        with self.assertRaisesRegex(InputError, "16 KiB"):
            reader.search_code("read_value")
    # test_single_long_line_cannot_bypass_output_budget：验证行数限制不能代替工具字节预算。


if __name__ == "__main__":
    unittest.main()
