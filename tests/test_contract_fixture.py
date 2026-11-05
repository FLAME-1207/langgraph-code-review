"""检查跨文件验收样例的隔离条件，不模拟真实模型结论。"""

from pathlib import Path
import tempfile
import unittest

from code_review.context import collect_context, read_committed_text
from code_review.git_input import prepare_review, run_git
from code_review.repository import RepositoryReader
from contract_fixture import CHANGE_INTENT, create_contract_demo


class ContractFixtureTests(unittest.TestCase):
    def setUp(self) -> None:
        """创建成对Git样例并冻结两个比较范围。"""
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self._repo = Path(self._temp.name) / "contract"
        create_contract_demo(self._repo)
        self._plain = prepare_review(self._repo, "plain-base", "plain-head", CHANGE_INTENT)
        self._guarded = prepare_review(self._repo, "guarded-base", "guarded-head", CHANGE_INTENT)
    # setUp：准备相同变更但调用方不同的受控Git比较。

    def test_both_comparisons_change_only_callee(self) -> None:
        """两个比较均只修改label.cpp，调用方在各自比较中不变。"""
        for snapshot in (self._plain, self._guarded):
            self.assertEqual(snapshot["changed_files"], [{"status": "M", "path": "label.cpp"}])
            before = read_committed_text(self._repo, snapshot["base_sha"], "caller.cpp")
            after = read_committed_text(self._repo, snapshot["head_sha"], "caller.cpp")
            self.assertEqual(before, after)
    # test_both_comparisons_change_only_callee：验证实验确实需要补查未修改调用方。

    def test_initial_semantic_material_is_identical(self) -> None:
        """初始差异、变更全文、规则和修改目的相同，只有版本哈希不同。"""
        plain = collect_context(self._plain)
        guarded = collect_context(self._guarded)
        self.assertEqual(plain["diff"], guarded["diff"])
        self.assertEqual(plain["source_context"], guarded["source_context"])
        self.assertEqual(plain["review_rules"]["content"], guarded["review_rules"]["content"])
        self.assertEqual(plain["intent"], guarded["intent"])
        self.assertEqual([item["path"] for item in plain["source_context"]], ["label.cpp"])
    # test_initial_semantic_material_is_identical：防止初始提示词泄露正反例区别或评测答案。

    def test_reading_caller_exposes_the_difference(self) -> None:
        """工具可发现调用方并读出是否具有空指针保护。"""
        plain = RepositoryReader(self._plain)
        guarded = RepositoryReader(self._guarded)
        for reader in (plain, guarded):
            hits = reader.search_code("load_label")["hits"]
            self.assertTrue(any(item["path"] == "caller.cpp" for item in hits))
        plain_text = str(plain.read_code("caller.cpp"))
        guarded_text = str(guarded.read_code("caller.cpp"))
        self.assertNotIn("label == nullptr", plain_text)
        self.assertIn("label == nullptr", guarded_text)
        self.assertIn("std::strlen(load_label(custom))", plain_text)
    # test_reading_caller_exposes_the_difference：验证工具证据包含初始输入没有的调用约束。

    def test_target_repository_contains_only_review_material(self) -> None:
        """被查阅仓库只包含源码和规则，不包含评测答案或样例标签说明。"""
        files = run_git(self._repo, "ls-tree", "-r", "--name-only", self._plain["head_sha"]).decode().splitlines()
        self.assertEqual(files, ["REVIEW.md", "caller.cpp", "label.cpp"])
    # test_target_repository_contains_only_review_material：验证评测说明留在评测侧而非模型读取仓库。

    def test_existing_repository_is_preserved(self) -> None:
        """重复创建不能覆盖原版本或改变比较结果。"""
        with self.assertRaises(FileExistsError):
            create_contract_demo(self._repo)
        self.assertEqual(prepare_review(self._repo, "plain-base", "plain-head", CHANGE_INTENT), self._plain)
    # test_existing_repository_is_preserved：验证已创建的实验记录不会被重复操作覆盖。


if __name__ == "__main__":
    unittest.main()
