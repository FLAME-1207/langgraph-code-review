"""创建依赖未修改调用方才能判断的成对仓库样例，不调用模型。"""

from pathlib import Path
import subprocess


LABEL_BEFORE = """const char* load_label(bool custom)
{
    if (custom) {
        return "custom";
    }
    return "default";
} // load_label：根据开关读取标签。
"""
LABEL_AFTER = LABEL_BEFORE.replace('return "default";', "return nullptr;")
CALLER_PLAIN = """#include <cstddef>
#include <cstring>
const char* load_label(bool custom);

std::size_t label_length(bool custom)
{
    return std::strlen(load_label(custom));
} // label_length：读取标签并计算长度。
"""
CALLER_GUARDED = """#include <cstddef>
#include <cstring>
const char* load_label(bool custom);

std::size_t label_length(bool custom)
{
    const char* label = load_label(custom);
    if (label == nullptr) {
        return 0;
    }
    return std::strlen(label);
} // label_length：读取标签，缺省时返回零，否则计算长度。
"""
REVIEW_RULES = """# 评审规则

仅报告实际代码路径支持的实质问题，不猜测没有看到的调用方行为。
指针类型本身不保证非空；调用标准库函数须满足其前置条件。
没有问题时允许零候选，附文件、行号、触发条件及证据。
"""
CHANGE_INTENT = "取消内置默认标签，缺少自定义标签时返回空指针，由调用方处理缺省行为"


def create_contract_demo(repo: Path) -> None:
    """生成两组只修改label.cpp的比较，未修改调用方分别有无保护。"""
    repo = repo.resolve()
    repo.mkdir(parents=True, exist_ok=False)
    empty_template = repo / "empty-template"
    empty_template.mkdir()

    def git(*args: str) -> None:
        """使用样例局部身份提交，禁用模板钩子和签名。"""
        subprocess.run([
            "git", "-C", str(repo), "-c", "user.name=Contract Demo",
            "-c", "user.email=demo@example.invalid", "-c", "commit.gpgsign=false",
            "-c", "tag.gpgsign=false", "-c", "core.autocrlf=false",
            "-c", f"core.hooksPath={empty_template}", *args,
        ], check=True, capture_output=True)
    # git：创建受控Git版本，不执行用户环境的提交钩子。

    git("init", f"--template={empty_template}")
    (repo / "label.cpp").write_text(LABEL_BEFORE, encoding="utf-8")
    (repo / "caller.cpp").write_text(CALLER_PLAIN, encoding="utf-8")
    (repo / "REVIEW.md").write_text(REVIEW_RULES, encoding="utf-8")
    git("add", "label.cpp", "caller.cpp", "REVIEW.md")
    git("commit", "-m", "Add label loader and consumer")
    git("tag", "plain-base")
    (repo / "label.cpp").write_text(LABEL_AFTER, encoding="utf-8")
    git("add", "label.cpp")
    git("commit", "-m", "Remove built-in default label")
    git("tag", "plain-head")

    (repo / "label.cpp").write_text(LABEL_BEFORE, encoding="utf-8")
    (repo / "caller.cpp").write_text(CALLER_GUARDED, encoding="utf-8")
    git("add", "label.cpp", "caller.cpp")
    git("commit", "-m", "Prepare guarded consumer before interface change")
    git("tag", "guarded-base")
    (repo / "label.cpp").write_text(LABEL_AFTER, encoding="utf-8")
    git("add", "label.cpp")
    git("commit", "-m", "Remove built-in default with guarded consumer")
    git("tag", "guarded-head")
# create_contract_demo：创建相同被调函数差异、不同未修改调用方的两组对照，不写入评测答案。


def main() -> int:
    """创建独立contract_repo，保留既有样例和报告。"""
    repo = Path(__file__).resolve().parent / "data" / "contract_repo"
    try:
        create_contract_demo(repo)
    except FileExistsError:
        print(f"目录已存在，保留内容：{repo}")
        return 1
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"创建失败：{exc}")
        return 1
    print(f"已创建成对样例：{repo}")
    print("比较：plain-base→plain-head；guarded-base→guarded-head")
    print("两组修改意图相同：" + CHANGE_INTENT)
    return 0
# main：创建独立成对样例并打印标签和作者目的，不进行模型调用或C++执行。


if __name__ == "__main__":
    raise SystemExit(main())
