"""验证真实图的状态传递、路由和失败传播；无模型、无固定审查答案。"""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from code_review.context import collect_context
from code_review.git_input import InputError, prepare_review
from demo_fixture import create_demo

try:
    from code_review.graph import build_graph
except ModuleNotFoundError as exc:
    if exc.name != "langgraph":
        raise
    build_graph = None


@unittest.skipIf(build_graph is None, "未安装 LangGraph；请用项目虚拟环境运行图测试")
class GraphTests(unittest.TestCase):
    def setUp(self) -> None:
        """创建真实样例仓库和编译后的图。"""
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self._repo = Path(self._temp.name) / "demo"
        create_demo(self._repo)
        self._graph = build_graph()
        self._request = {
            "repo": str(self._repo), "base": "base", "head": "buggy", "intent": "检查边界",
        }
    # setUp：为每项测试创建独立仓库、真实图和请求参数。

    def test_graph_output_matches_direct_collection(self) -> None:
        """图调度后的证据与直接调用相同，输出过滤原始版本名称。"""
        expected = collect_context(prepare_review(self._repo, "base", "buggy", "检查边界"))
        actual = self._graph.invoke(self._request)
        self.assertEqual(actual, expected)
        self.assertNotIn("base", actual)
        self.assertNotIn("head", actual)
    # test_graph_output_matches_direct_collection：验证图的最终证据与已有函数一致。

    def test_updates_show_two_nodes(self) -> None:
        """通过真实 updates 事件观察两个节点依次执行和部分更新。"""
        updates = list(self._graph.stream(self._request, stream_mode="updates"))
        self.assertEqual([next(iter(update)) for update in updates], ["prepare_review", "collect_context"])
        prepared = updates[0]["prepare_review"]
        collected = updates[1]["collect_context"]
        self.assertEqual(prepared["status"], "prepared")
        self.assertEqual(collected["status"], "context_ready")
        self.assertEqual(collected["review_rules"]["commit_sha"], prepared["head_sha"])
        self.assertNotIn("diff", collected)
    # test_updates_show_two_nodes：验证节点顺序、head 规则来源和局部字段更新。

    def test_no_changes_skips_collection(self) -> None:
        """无差异只执行准备节点，不进入上下文收集。"""
        request = {**self._request, "head": "base"}
        with patch("code_review.graph.collect_context", side_effect=AssertionError("不应执行")):
            updates = list(self._graph.stream(request, stream_mode="updates"))
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0]["prepare_review"]["status"], "no_changes")
    # test_no_changes_skips_collection：验证条件边让空差异直接结束。

    def test_invalid_revision_never_reaches_collection(self) -> None:
        """输入准备失败时异常传给调用方，后继节点不执行。"""
        with patch("code_review.graph.collect_context") as collector:
            with self.assertRaises(InputError):
                self._graph.invoke({**self._request, "head": "missing"})
            collector.assert_not_called()
    # test_invalid_revision_never_reaches_collection：验证非法提交阻止后继节点运行。

    def test_collection_error_is_not_success(self) -> None:
        """收集节点失败时不生成成功状态或空问题结论。"""
        with patch("code_review.graph.collect_context", side_effect=InputError("head 缺少规则")):
            with self.assertRaisesRegex(InputError, "head 缺少规则"):
                self._graph.invoke(self._request)
    # test_collection_error_is_not_success：验证节点错误原样向外传播。


if __name__ == "__main__":
    unittest.main()
