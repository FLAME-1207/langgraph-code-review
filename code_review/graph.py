"""最小真实图：准备输入 → 有差异时收集上下文 → 结束，无模型调用。"""

from typing import Literal, TypedDict

from langgraph.graph import END, START, StateGraph

from .context import ReviewContext, collect_context
from .git_input import prepare_review


class ReviewRequest(TypedDict):
    repo: str
    base: str
    head: str
    intent: str


class ReviewState(ReviewContext, total=False):
    base: str
    head: str


def prepare_node(state: ReviewState) -> dict:
    """调用既有输入准备函数，写入固定版本材料及空的上下文初始值。"""
    snapshot = prepare_review(state["repo"], state["base"], state["head"], state["intent"])
    return {
        **snapshot, "source_context": [], "review_rules": None,
        "coverage": "not_collected",
    }
# prepare_node：调用输入准备函数，为后续节点写入版本、差异与初始上下文字段。


def route_after_prepare(state: ReviewState) -> Literal["collect", "done"]:
    """存在变更时收集上下文，无差异时直接结束。"""
    return "collect" if state["changed_files"] else "done"
# route_after_prepare：根据变更文件清单选择继续收集或直接结束。


def context_node(state: ReviewState) -> dict:
    """调用既有上下文函数，仅返回本节点更新的字段。"""
    context = collect_context(state)
    return {
        "source_context": context["source_context"],
        "review_rules": context["review_rules"],
        "coverage": context["coverage"],
        "status": context["status"],
    }
# context_node：收集固定版本的源码和 head 规则，返回上下文及状态更新。


def build_graph():
    """构建并编译两节点图，输出材料字段，不对外返回原始分支或标签名。"""
    builder = StateGraph(ReviewState, input_schema=ReviewRequest, output_schema=ReviewContext)
    builder.add_node("prepare_review", prepare_node)
    builder.add_node("collect_context", context_node)
    builder.add_edge(START, "prepare_review")
    builder.add_conditional_edges(
        "prepare_review", route_after_prepare, {"collect": "collect_context", "done": END},
    )
    builder.add_edge("collect_context", END)
    return builder.compile()
# build_graph：注册节点、条件边与出口，编译成可 invoke 或 stream 的图。
