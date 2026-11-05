"""创建受控 Git 样例；答案不会被写入被审查仓库。"""

from pathlib import Path
import argparse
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

CALLER_SOURCE = """#include <cstddef>
#include <vector>
bool read_value(const std::vector<int>&, std::size_t, int&);

bool fetch_first(const std::vector<int>& values, int& out)
{
    return read_value(values, 0, out);
} // fetch_first：尝试读取首个元素，返回读取结果。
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


def create_cross_file_demo(repo: Path) -> None:
    """创建独立跨文件仓库，新增调用方后仅修改被调用函数。"""
    create_demo(repo)
    repo = repo.resolve()

    def git(*args: str) -> None:
        """为跨文件样例提交版本，禁止外部钩子和签名。"""
        subprocess.run([
            "git", "-C", str(repo), "-c", "user.name=Review Demo", "-c", "user.email=demo@example.invalid",
            "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", "-c", "core.autocrlf=false",
            "-c", f"core.hooksPath={repo / 'empty-template'}", *args,
        ], check=True, capture_output=True)
    # git：提交跨文件样例，不触发用户环境中的提交钩子。

    (repo / "caller.cpp").write_text(CALLER_SOURCE, encoding="utf-8")
    git("add", "caller.cpp")
    git("commit", "-m", "Add caller before callee change")
    git("tag", "context-base")
    (repo / "read_value.cpp").write_text(BASE_SOURCE.replace("index >=", "index >"), encoding="utf-8")
    git("add", "read_value.cpp")
    git("commit", "-m", "Change callee boundary only")
    git("tag", "context-head")
# create_cross_file_demo：建立独立跨文件样例，调用方在两个目标版本之间保持不变。


def main() -> int:
    """按选项创建默认或独立跨文件样例，打印位置且拒绝覆盖。"""
    parser = argparse.ArgumentParser(description="创建离线受控仓库，不覆盖已有目录")
    parser.add_argument("--cross-file", action="store_true", help="创建独立跨文件样例")
    args = parser.parse_args()
    repo = Path(__file__).resolve().parent / "data" / ("cross_file_repo" if args.cross_file else "demo_repo")
    try:
        create_cross_file_demo(repo) if args.cross_file else create_demo(repo)
    except FileExistsError:
        print(f"样例目录已存在，保留现有内容：{repo}")
        return 1
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"创建失败：{exc}")
        return 1
    print(f"已创建样例仓库：{repo}")
    print("可比较：context-base→context-head" if args.cross_file else "可比较：base→buggy、buggy→fixed、fixed→clean")
    return 0
# main: 创建默认演示仓库并打印位置，不覆盖已有演示。


if __name__ == "__main__":
    raise SystemExit(main())
