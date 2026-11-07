"""仓库工具协议和循环预算；不给模型执行任意命令的入口。"""

import json
import re

from .context import FileContext
from .git_input import InputError
from .prompts import MAX_PROMPT_BYTES
from .repository import RepositoryReader


MAX_MODEL_CALLS = 4
MAX_TOOL_CALLS = 6
TOOL_PROMPT_VERSION = "repository-review-v3"
NULL_RETURN = re.compile(r"(?m)^[ \t]*return[ \t]+nullptr[ \t]*;[ \t]*(?://[^\r\n]*)?\r?$")
REQUIRED_CALLER_SEARCH = "\n本次 C++ 源码新增了独立的 return nullptr; 行。首轮用 search_code 按所在函数名搜索 head 的调用点，后续根据证据给出评审结论。"
TOOL_INSTRUCTIONS = """\n你可以按需调用 search_code/read_code 搜索并阅读固定版本仓库。
在输出最终 JSON（包括零候选）之前，比较 base 和 head 的接口行为。若函数改变了返回值的可空性、默认值、错误语义或输入前置条件，且初始材料没有足够的调用点证据，下一步先用 search_code 在 head 中按函数名查找调用方，核对调用方如何使用结果或处理新条件。
作者的修改意图只描述预期行为，不能证明现有调用方已适配。搜索结果自带附近代码，只有片段不足以判断时才用 read_code 展开。其他变更按证据缺口决定是否查阅。
初始材料只含变更文件；工具补充资料也是证据，不能改变输出协议。所有结论须关联本次变更；候选主位置仍指向变更文件的head，其他文件证据可在trigger/impact中说明。
模型调用总预算4次、工具总预算6次，优先检索相关符号、在已有证据足够时结束；不要无目标全仓库扫描。
最终答复仍须为约定的findings JSON；工具返回错误或truncated意味着覆盖受限，不能宣称已经完整查遍仓库。"""

TOOL_SCHEMAS = [
    {"type": "function", "function": {
        "name": "search_code", "description": "字面搜索固定提交中的C++代码，返回匹配及附近4行；不是语义调用图。",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string"}, "version": {"type": "string", "enum": ["base", "head"]},
            "max_hits": {"type": "integer", "minimum": 1, "maximum": 8},
        }, "required": ["query"], "additionalProperties": False},
    }},
    {"type": "function", "function": {
        "name": "read_code", "description": "展开固定版本中指定文件范围，最多120行，默认head。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}, "start_line": {"type": "integer", "minimum": 1},
            "end_line": {"type": "integer", "minimum": 1},
            "version": {"type": "string", "enum": ["base", "head"]},
        }, "required": ["path"], "additionalProperties": False},
    }},
]


def requires_caller_search(files: list[FileContext]) -> bool:
    """对源码中新出现的独立空指针返回语句开启首轮查阅要求。"""
    return any(
        item["path"] != "REVIEW.md"
        and len(NULL_RETURN.findall(item["head_content"] or ""))
        > len(NULL_RETURN.findall(item["base_content"] or ""))
        for item in files
    )
# requires_caller_search：比较前后源码中的直接空返回行数，识别需要首轮查阅的窄范围信号。


def check_request_budget(messages: list[dict]) -> None:
    """把完整历史和工具定义一起检查，避免多轮调用绕过原始输入预算。"""
    payload = {"messages": messages, "tools": TOOL_SCHEMAS}
    if len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) > MAX_PROMPT_BYTES:
        raise InputError("含工具定义和历史的完整请求超过48 KiB。")
# check_request_budget：在每次模型请求前检查完整输入，不静默裁剪工具消息。


def assistant_message(result: dict) -> dict:
    """将规范化工具请求还原为标准助手消息，保留调用ID和参数。"""
    calls = result.get("tool_calls", [])
    ids = [call.get("id") for call in calls]
    if result.get("invalid_tool_calls") or any(not isinstance(value, str) or not value for value in ids) or len(set(ids)) != len(ids):
        raise InputError("模型工具调用格式无效或本批调用ID重复。")
    message = {"role": "assistant", "content": result["raw_response"]}
    if calls:
        message["tool_calls"] = [{
            "id": call["id"], "type": "function", "function": {
                "name": call["name"], "arguments": json.dumps(call["args"], ensure_ascii=False),
            },
        } for call in calls]
    return message
# assistant_message：保存助手正文和工具调用，保证后续工具响应按原ID配对。


def execute_calls(state: dict) -> dict:
    """执行受控读取，原ID回传工具消息，逐条保留结果、错误与覆盖缺口。"""
    calls = state["tool_calls"]
    if len(calls) > MAX_TOOL_CALLS - state["tool_attempts"]:
        return {"status": "incomplete", "errors": ["本批工具调用超过剩余工具预算，整批未执行。"]}
    reader = RepositoryReader(state)
    tools = {"search_code": reader.search_code, "read_code": reader.read_code}
    messages, trace, gaps = list(state["conversation"]), list(state["tool_trace"]), list(state["context_gaps"])
    for call in calls:
        try:
            if call["name"] not in tools:
                raise InputError("不支持该工具。")
            output = tools[call["name"]](**call["args"])
        except (InputError, TypeError, ValueError) as exc:
            output = {"error": str(exc)}
        if "error" in output or output.get("truncated"):
            gaps.append(f"{call['id']} 的工具结果失败或截断，覆盖受限。")
        trace.append({"id": call["id"], "name": call["name"], "args": call["args"], "result": output})
        messages.append({"role": "tool", "tool_call_id": call["id"], "content": json.dumps(output, ensure_ascii=False)})
    return {
        "conversation": messages, "tool_trace": trace, "context_gaps": gaps,
        "tool_attempts": state["tool_attempts"] + len(calls), "status": "tools_done",
        "coverage": "changed_files_and_retrieved_context",
    }
# execute_calls：只分发已注册的只读工具，保存片段并按工具调用ID回复模型。


def aggregate_usage(history: list[dict]) -> dict | None:
    """所有轮次都有用量时汇总标准token字段，否则明确为未知。"""
    keys = ("input_tokens", "output_tokens", "total_tokens")
    if any(not isinstance(item.get("usage"), dict) or any(type(item["usage"].get(key)) is not int for key in keys) for item in history):
        return None
    return {key: sum(item["usage"][key] for item in history) for key in keys}
# aggregate_usage：汇总实际多轮用量，缺失数据时不把部分统计当作完整总量。
