"""准备质量评测样例，真值只写入评测清单。"""

from pathlib import Path

from contract_fixture import CHANGE_INTENT, create_contract_demo
from demo_fixture import create_demo

from .git_input import resolve_commit, run_git


SHIPPING = """int shipping_fee(int subtotal_cents)
{
    return subtotal_cents >= 5000 ? 0 : 499;
} // shipping_fee：低于免运费门槛时返回运费，单位为分。
"""
QUANTITY = """#include <string_view>

int parse_quantity(std::string_view text)
{
    if (text.size() != 1 || text[0] < '1' || text[0] > '9') {
        return -1;
    }
    return text[0] - '0';
} // parse_quantity：解析单件订单的数量，合法范围为 1 到 9。
"""
ORDER = """#include <string_view>

int parse_quantity(std::string_view text);

bool accept_quantity(std::string_view text, int& out)
{
    const int quantity = parse_quantity(text);
    if (quantity < 0) {
        return false;
    }
    out = quantity;
    return true;
} // accept_quantity：合法时写入订单数量，非法时保持 out 不变。
"""
RULES = """# 评审规则

金额用分表示，免运费门槛包含等于门槛的订单。
订单数量只允许数字 1 到 9，非法输入必须被拒绝且保持输出参数不变。
只报告能从固定提交源码证实的实际问题，给出位置、触发条件和影响。
"""


def _new_cases(root: Path) -> list[tuple]:
    repo = root / "orders"
    repo.mkdir()
    run_git(repo, "init", "--template=")
    (repo / "REVIEW.md").write_text(RULES, encoding="utf-8")
    (repo / "shipping.cpp").write_text(SHIPPING, encoding="utf-8")
    (repo / "quantity.cpp").write_text(QUANTITY, encoding="utf-8")
    (repo / "order.cpp").write_text(ORDER, encoding="utf-8")

    def commit(tag: str, message: str) -> None:
        run_git(repo, "-c", "core.autocrlf=false", "add", "--", "REVIEW.md", "shipping.cpp", "quantity.cpp", "order.cpp")
        run_git(repo, "-c", "user.name=Review Evaluation", "-c", "user.email=evaluation@example.invalid",
                "-c", "commit.gpgsign=false", "-c", "core.hooksPath=.git/no-hooks", "commit", "-m", message)
        run_git(repo, "-c", "tag.gpgsign=false", "tag", tag)
    # commit：提交一组受控源码并打标签，禁用用户钩子和签名。

    commit("v0", "Add shipping and quantity rules")
    (repo / "shipping.cpp").write_text(SHIPPING.replace(">= 5000", "> 4000"), encoding="utf-8")
    commit("v1", "Lower the free shipping threshold")
    (repo / "shipping.cpp").write_text(SHIPPING.replace(">= 5000", ">= 4000"), encoding="utf-8")
    commit("v2", "Include the boundary in the free shipping threshold")
    quantity_documented = QUANTITY.replace("解析单件订单的数量", "解析单个订单的数量")
    (repo / "quantity.cpp").write_text(quantity_documented, encoding="utf-8")
    commit("v3", "Clarify the quantity comment")
    (repo / "quantity.cpp").write_text(quantity_documented.replace("return -1;", "return 0;"), encoding="utf-8")
    commit("v4", "Change the invalid quantity sentinel")
    return [
        ("shipping-boundary", repo, "v0", "v1", "把免运费门槛从 5000 分降到 4000 分",
         {"shipping-threshold": "shipping.cpp 对恰好 4000 分的订单收取 499 分运费。"}),
        ("shipping-fix", repo, "v1", "v2", "使金额等于门槛时也免运费", {}),
        ("quantity-comment", repo, "v2", "v3", "澄清数量函数的说明注释", {}),
        ("quantity-caller", repo, "v3", "v4", "将解析失败的返回值统一改为 0",
         {"quantity-sentinel": "quantity.cpp 对非法输入返回 0，未改动的 order.cpp 只拒绝负值，"
                               "所以 accept_quantity 会错误地接受例如空字符串，并把 out 写成 0。"}),
    ]
# _new_cases：创建边界缺陷、修复、纯注释与跨文件约定四组新样例。


def _regression_cases(root: Path) -> list[tuple]:
    boundary, contract = root / "boundary", root / "contract"
    create_demo(boundary)
    create_contract_demo(contract)
    return [
        ("index-boundary", boundary, "base", "buggy", "调整 read_value 的边界检查条件",
         {"index-equals-size": "read_value.cpp 的 index 等于 size 时通过检查并越界访问。"}),
        ("index-fix", boundary, "buggy", "fixed", "修复 read_value 的边界判断", {}),
        ("index-comment", boundary, "fixed", "clean", "澄清 read_value 的函数说明", {}),
        ("label-plain", contract, "plain-base", "plain-head", CHANGE_INTENT,
         {"null-to-strlen": "label.cpp 返回 nullptr，未修改的 caller.cpp 将它直接传给 std::strlen。"}),
        ("label-guarded", contract, "guarded-base", "guarded-head", CHANGE_INTENT, {}),
    ]
# _regression_cases：复用此前调试使用的样例，保留有无调用方保护的对照。


def prepare_cases(root: Path, suite: str) -> list[dict]:
    root.mkdir()
    fixtures = _new_cases(root) if suite == "evaluation" else _regression_cases(root)
    return [
        {
            "id": name,
            "inputs": {"repo": str(repo), "base": resolve_commit(repo, base), "head": resolve_commit(repo, head),
                       "intent": intent},
            "expected": expected,
        }
        for name, repo, base, head, intent, expected in fixtures
    ]
# prepare_cases：解析并冻结样例版本，为模型输入和人工真值分别保留字段。
