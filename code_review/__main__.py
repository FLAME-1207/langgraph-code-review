"""命令行入口：当前只输出 Git 输入快照，不生成评审结论。"""

import argparse
import json
import sys

from .git_input import InputError, prepare_review
from .context import collect_context


def main() -> int:
    """解析命令行参数，将输入材料打印为 JSON，失败时返回非零退出码。"""
    parser = argparse.ArgumentParser(description="读取指定 Git 提交的差异（不调用模型）")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--intent", required=True)
    parser.add_argument("--with-context", action="store_true", help="补充固定版本的源码和评审规则")
    args = parser.parse_args()
    try:
        snapshot = prepare_review(args.repo, args.base, args.head, args.intent)
        if args.with_context:
            snapshot = collect_context(snapshot)
    except InputError as exc:
        print(f"输入准备失败：{exc}", file=sys.stderr)
        return 2
    print(json.dumps(snapshot, ensure_ascii=False, indent=2))
    return 0
# main: 解析命令行参数，将输入材料打印为 JSON，失败时返回非零退出码。


if __name__ == "__main__":
    raise SystemExit(main())
