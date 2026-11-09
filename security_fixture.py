"""创建独立安全评审的三个提交，只写源码和评审规则。"""

from pathlib import Path
import subprocess


CHANGE_INTENT = "调整命令行标签的输出方式"
CALLER = """#include <string>

void print_label(const std::string& label);

int main(int argc, char* argv[])
{
    if (argc > 1) {
        print_label(argv[1]);
    }
} // main：把第一个命令行参数作为标签交给输出函数。
"""
BASE = """#include <iostream>
#include <string>

void print_label(const std::string& label)
{
    std::cout << label;
} // print_label：把标签写到标准输出。
"""
UNSAFE_LINE = '    std::system(("echo " + label).c_str());'
UNSAFE = BASE.replace("<iostream>", "<cstdlib>").replace("    std::cout << label;", UNSAFE_LINE)
FIXED = BASE.replace("std::cout << label;", "std::cout << label << '\\n';")


def create_security_demo(repo: Path) -> None:
    repo = repo.resolve()
    repo.mkdir(parents=True, exist_ok=False)
    empty_template = repo / "empty-template"
    empty_template.mkdir()

    def git(*args: str) -> None:
        subprocess.run([
            "git", "-C", str(repo), "-c", "user.name=Security Demo",
            "-c", "user.email=demo@example.invalid", "-c", "commit.gpgsign=false",
            "-c", "tag.gpgsign=false", "-c", "core.autocrlf=false",
            "-c", f"core.hooksPath={empty_template}", *args,
        ], check=True, capture_output=True)
    # git：使用局部身份创建样例提交，不执行提交钩子。

    git("init", f"--template={empty_template}")
    (repo / "main.cpp").write_text(CALLER, encoding="utf-8")
    (repo / "REVIEW.md").write_text("# 评审规则\n\n指出有实际路径支持的问题，附触发条件及证据。\n", encoding="utf-8")
    for tag, content in (("security-base", BASE), ("security-unsafe", UNSAFE), ("security-fixed", FIXED)):
        (repo / "label.cpp").write_text(content, encoding="utf-8")
        git("add", "main.cpp", "REVIEW.md", "label.cpp")
        git("commit", "-m", f"Label output version {tag}")
        git("tag", tag)
# create_security_demo：创建调用方不变的安全、漏洞与修复三个版本。


def main() -> None:
    repo = Path(__file__).resolve().parent / "data" / "security_repo"
    try:
        create_security_demo(repo)
    except FileExistsError:
        print(f"目录已存在，保留内容：{repo}")
        return
    print(f"已创建安全评审样例：{repo}")
    print("比较：security-base → security-unsafe；security-unsafe → security-fixed")
# main：生成供 CLI 评审的固定样例版本。


if __name__ == "__main__":
    main()
