"""用人工响应演示候选校验，源码取自现有 Git 样例，不调用模型。"""

import json
from pathlib import Path

from code_review.context import collect_context
from code_review.findings import validate_response
from code_review.git_input import InputError, prepare_review


def main() -> int:
    """对真实样例源码分别演示有效候选、零候选、错误行号与非法 JSON。"""
    repo = Path(__file__).resolve().parent / "data" / "demo_repo"
    try:
        context = collect_context(prepare_review(repo, "base", "buggy", "离线演示边界检查"))
    except InputError as exc:
        print(f"读取样例失败：{exc}")
        return 2
    candidate = {
        "title": "相等边界未拦截", "path": "read_value.cpp", "start_line": 6, "end_line": 6,
        "severity": "high", "origin": "introduced", "trigger": "index 等于 values.size()",
        "impact": "继续访问 values[index] 越界，行为未定义",
        "evidence": "if (index > values.size()) {", "suggested_fix": "恢复 >= 判断",
    }
    cases = {
        "人工有效候选": json.dumps({"findings": [candidate]}, ensure_ascii=False),
        "人工零候选": '{"findings": []}',
        "人工错误行号": json.dumps({"findings": [{**candidate, "start_line": 999, "end_line": 999}]}, ensure_ascii=False),
        "人工非法 JSON": "not json",
    }
    print("以下响应均由人工编写，仅演示校验行为，不代表模型检出结果。")
    for name, response in cases.items():
        print(f"\n{name}：")
        print(json.dumps(validate_response(response, context), ensure_ascii=False, indent=2))
    return 0
# main：读取真实 Git 样例并展示四种人工响应的校验结果，不请求模型。


if __name__ == "__main__":
    raise SystemExit(main())
