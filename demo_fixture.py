"""创建受控 Git 样例；答案不会被写入被审查仓库。"""

from pathlib import Path
import subprocess


BASE_SOURCE = """#include <cstddef>
#include <vector>

bool read_value(const std::vector<int>& values, std::size_t index, int& out)
{
    if (index >= values.size()) {
        return false;
    }
    out = values[index];
    return true;
} // read_value：按下标读取元素，越界时返回 false 且不修改输出参数。
"""

RULES = """# 评审规则

read_value 的约定：下标合法时返回 true 并写入 out；越界时返回 false，且保持 out 不变。
只报告有代码依据的实质问题，指出文件、行号、触发条件与影响；没有问题时允许零条。
"""


def create_demo(repo: Path) -> None:
    """在新目录创建 base、buggy、fixed、clean 标签，已有目录则停止。"""
    repo = repo.resolve()
    repo.mkdir(parents=True, exist_ok=False)
    # 不继承用户 Git 模板中的 hooks，提交也不执行外部 hooks 或 GPG。
    empty_template = repo / "empty-template"
    empty_template.mkdir()

    def git(*args: str) -> None:
        """执行样例仓库命令，为样例提交设置局部身份并禁用钩子。"""
        subprocess.run([
            "git", "-C", str(repo),
            "-c", "user.name=Review Demo", "-c", "user.email=demo@example.invalid",
            "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false",
            "-c", "core.autocrlf=false", "-c", f"core.hooksPath={empty_template}",
            *args,
        ], check=True, capture_output=True)
    # git: 执行样例仓库命令，为样例提交设置局部身份并禁用钩子。

    git("init", f"--template={empty_template}")
    source = repo / "read_value.cpp"
    source.write_text(BASE_SOURCE, encoding="utf-8")
    (repo / "REVIEW.md").write_text(RULES, encoding="utf-8")
    git("add", "read_value.cpp", "REVIEW.md")
    git("commit", "-m", "Add checked element access")
    git("tag", "base")

    versions = [
        ("buggy", BASE_SOURCE.replace("index >=", "index >"), "Change boundary check"),
        ("fixed", BASE_SOURCE, "Restore boundary check"),
        ("clean", BASE_SOURCE.replace("按下标读取元素", "安全地按下标读取元素"), "Clarify comment"),
    ]
    for tag, text, message in versions:
        source.write_text(text, encoding="utf-8")
        git("add", "read_value.cpp")
        git("commit", "-m", message)
        git("tag", tag)
# create_demo: 在新目录创建 base、buggy、fixed、clean 标签，已有目录则停止。


def main() -> int:
    """创建默认演示仓库并打印位置，不覆盖已有演示。"""
    repo = Path(__file__).resolve().parent / "data" / "demo_repo"
    try:
        create_demo(repo)
    except FileExistsError:
        print(f"样例目录已存在，保留现有内容：{repo}")
        return 1
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"创建失败：{exc}")
        return 1
    print(f"已创建样例仓库：{repo}")
    print("可比较：base→buggy、buggy→fixed、fixed→clean")
    return 0
# main: 创建默认演示仓库并打印位置，不覆盖已有演示。


if __name__ == "__main__":
    raise SystemExit(main())
