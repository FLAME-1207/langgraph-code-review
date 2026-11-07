"""DeepSeek 单次调用适配，不自动重试，不把密钥放入图 State。"""

from time import perf_counter

from langchain_deepseek import ChatDeepSeek


class ModelCallError(RuntimeError):
    """模型调用失败；错误信息不包含密钥或原始请求头。"""


class DeepSeekReviewer:
    def __init__(self, api_key: str, model_name: str = "deepseek-flash", **client_options):
        """配置单次调用，可在测试中注入离线 HTTP 客户端。"""
        self._model_name = model_name
        self._model = ChatDeepSeek(
            model=model_name, api_key=api_key, base_url="https://api.deepseek.com",
            max_tokens=2500, timeout=60, max_retries=0, streaming=False,
            # 由 SDK 合并进请求体，避免适配器选择自动 parse 后在截断时丢失正文。
            extra_body={"thinking": {"type": "disabled"}, "response_format": {"type": "json_object"}},
            **client_options,
        )
    # __init__：创建 DeepSeek 调用配置，关闭思考、流式输出及自动重试；此处不发送请求。

    @property
    def model_name(self) -> str:
        """返回请求使用的模型名称，不暴露凭据。"""
        return self._model_name
    # model_name：提供模型标识供运行记录使用。

    def complete(self, messages: list[dict], tools: list[dict] | None = None,
                 *, tool_choice: str | None = None) -> dict:
        """执行一次请求并提取响应正文、结束原因、模型与实际用量。"""
        started = perf_counter()
        try:
            runnable = self._model.bind_tools(tools, tool_choice=tool_choice) if tools else self._model
            response = runnable.invoke(messages)
        except Exception as exc:
            code = getattr(exc, "status_code", None)
            raise ModelCallError(f"模型请求失败：{type(exc).__name__}，HTTP={code}；未自动重试。") from None
        if not isinstance(response.content, str):
            raise ModelCallError("模型返回了非文本正文，无法进行候选校验。")
        result = {
            "raw_response": response.content,
            "finish_reason": response.response_metadata.get("finish_reason"),
            "model": response.response_metadata.get("model_name", self._model_name),
            "requested_model": self._model_name, "usage": response.usage_metadata,
            "model_elapsed_seconds": round(perf_counter() - started, 3),
        }
        if tools:
            result.update(tool_calls=response.tool_calls, invalid_tool_calls=response.invalid_tool_calls)
        return result
    # complete：只请求一次模型，返回原始正文及用量；服务错误使用不泄露凭据的说明。
