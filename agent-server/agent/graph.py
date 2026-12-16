"""LangGraph agent：模型节点和工具节点，外加确认与限额。

`create_agent` 编出来的图就是原来手写的那个循环：

    model → 有 tool_calls？ → tools → model
                      ↘ 没有 → 结束

`add_note` 在工具执行前打断，等用户接受或拒绝后再继续。
限额在每次调模型、每次执行工具之前检查。
"""

from __future__ import annotations

import json
import os
from typing import Any, Callable

from langchain.agents import create_agent
from langchain.agents.middleware import (
    AgentMiddleware,
    HumanInTheLoopMiddleware,
    ModelRequest,
    ModelResponse,
)
from langchain_core.language_models import LanguageModelInput
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.tools import BaseTool
from langchain_deepseek import ChatDeepSeek
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph.state import CompiledStateGraph
from langgraph.store.base import BaseStore

from .limits import LimitTracker
from .errors import ErrorCode, ApplicationError, make_error
from .runtime.context import LimitStop, current_run
from .runtime.models import configure_model
from .runtime.trace import span
from .runtime.retry import (
    RetryPolicy,
    call_with_retry,
    acall_with_retry,
    current_attempt,
    is_transient,
    reserve_model_attempt,
)
from .memory.short_term import SessionState
from .tool_result import ToolResult
from .tools import write_key

Log = Callable[[str], None]


class ReasoningDeepSeek(ChatDeepSeek):
    """把思考文本带回下一轮请求。

    DeepSeek 开了思考模式之后，带工具的后续请求必须带上 reasoning_content，
    否则接口会 400。官方集成只把它留在 additional_kwargs 里，这里补回请求体。
    """

    def _get_request_payload(
        self,
        input_: LanguageModelInput,
        *,
        stop: list[str] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        assistants = [
            message
            for message in self._convert_input(input_).to_messages()
            if isinstance(message, AIMessage)
        ]
        index = 0
        for raw in payload.get("messages") or []:
            if raw.get("role") != "assistant":
                continue
            if index >= len(assistants):
                break
            message = assistants[index]
            index += 1
            reasoning = _reasoning_of(message)
            if reasoning:
                raw["reasoning_content"] = reasoning
        return payload


def _check_tool_calls(messages, calls, read_only):
    """Check the current user turn, including results restored from a checkpoint."""
    if not calls:
        return
    ids = [call.get("id") for call in calls]
    if any(not i or not i.strip() for i in ids) or len(set(ids)) != len(ids):
        raise ApplicationError(make_error(ErrorCode.INVALID_ARGUMENT, source="tool"))
    writes = {write_key(c["name"], c["args"]) for c in calls if c["name"] not in read_only}
    completed = set()
    for message in reversed(messages):
        if isinstance(message, HumanMessage):
            break
        if isinstance(message, ToolMessage):
            result = ToolResult.from_message(message)
            if result.error and (message.name not in read_only or result.status != "failed"):
                raise ApplicationError(result.error)
            completed.add(message.tool_call_id)
        elif isinstance(message, AIMessage):
            for call in message.tool_calls:
                if call["id"] in completed and write_key(call["name"], call["args"]) in writes:
                    raise ApplicationError(make_error(ErrorCode.DUPLICATE_WRITE, source="tool",
                                                      operation=call["name"]))


class ApprovalMiddleware(HumanInTheLoopMiddleware):
    # Preserve the node name in existing checkpoints.
    name = "HumanInTheLoopMiddleware"

    def after_model(self, state, runtime):
        update = super().after_model(state, runtime)
        # LangChain normally wraps rejected calls in English prose.
        for message in (update or {}).get("messages", []):
            if isinstance(message, ToolMessage) and message.status == "error":
                message.content = rejected_message(message.name)
        return update


class BudgetMiddleware(AgentMiddleware):
    """Stateless middleware: each graph invocation reads its own RunContext."""

    def before_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        context = current_run()
        if context is not None:
            context.check()
        return None

    async def abefore_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        return self.before_model(state, runtime)

    def _request(self, request: ModelRequest) -> ModelRequest:
        context = current_run()
        settings = {}
        if context is not None:
            context.check()
            size = sum(
                len(str(message.content))
                + len(
                    json.dumps(getattr(message, "tool_calls", []), ensure_ascii=False)
                )
                for message in request.messages
            )
            size += len(str(getattr(request.system_message, "content", "")))
            size += sum(len(str(getattr(tool, "args", tool))) for tool in request.tools)
            remaining = (
                context.tracker.limits.token_budget - context.tracker.total_tokens
            )
            if size >= remaining:
                raise LimitStop(
                    "token_budget", "输入超过本次运行剩余上下文预算，请缩短输入"
                )
            if hasattr(request.model, "request_timeout"):
                settings["max_tokens"] = min(
                    getattr(request.model, "max_tokens", None) or remaining,
                    remaining - size,
                )
        attempt = current_attempt()
        timeout = attempt.timeout if attempt is not None else 15
        return request.override(
            model=configure_model(request.model, timeout=timeout, **settings)
        )

    def _retry_decision(self, holder, exc):
        request = holder[0]
        if _thinking_unsupported(exc) and getattr(request.model, "extra_body", None):
            holder[0] = request.override(
                model=request.model.model_copy(update={"extra_body": None})
            )
            context = current_run()
            if context is not None:
                context.log("思考模式不可用，下一次尝试使用普通模式")
            return True
        return is_transient(exc)

    def _after(self, response: Any, request: ModelRequest) -> Any:
        context = current_run()
        if context is not None:
            _record_usage(response, context.tracker)
            context.check()
        for message in response.result if isinstance(response, ModelResponse) else [response]:
            if isinstance(message, AIMessage) and message.tool_calls:
                read_only = {t.name for t in request.tools
                             if (getattr(t, "metadata", None) or {}).get("read_only") is True}
                _check_tool_calls(request.state["messages"], message.tool_calls, read_only)
        return response

    def wrap_model_call(self, request: ModelRequest, handler: Callable) -> Any:
        holder = [request]
        response = call_with_retry(
            lambda: handler(self._request(holder[0])),
            policy=RetryPolicy.configured("model"),
            label="model",
            before_attempt=reserve_model_attempt,
            retry_if=lambda exc: self._retry_decision(holder, exc),
        )
        return self._after(response, request)

    async def awrap_model_call(self, request: ModelRequest, handler: Callable) -> Any:
        holder = [request]
        response = await acall_with_retry(
            lambda: handler(self._request(holder[0])),
            policy=RetryPolicy.configured("model"),
            label="model",
            before_attempt=reserve_model_attempt,
            retry_if=lambda exc: self._retry_decision(holder, exc),
        )
        return self._after(response, request)

    def _before_tool(self, request) -> None:
        context = current_run()
        if context is not None:
            context.check()
            # The persisted human message survives a new run ID on approval/resume.
            context.user_message_id = next(
                (m.id for m in reversed(request.state["messages"]) if isinstance(m, HumanMessage)), None
            )
            reason = context.tracker.start_tool()
            if reason:
                raise LimitStop(reason, f"执行工具前达到限制：{reason}")

    def _duplicate_in_batch(self, request):
        if (getattr(request.tool, "metadata", None) or {}).get("read_only") is True:
            return None
        current = request.tool_call
        for message in reversed(request.state["messages"]):
            if not isinstance(message, AIMessage):
                continue
            for call in message.tool_calls:
                if call["id"] == current["id"]:
                    return None
                if call["name"] == current["name"] and call["args"] == current["args"]:
                    error = make_error(ErrorCode.DUPLICATE_WRITE, source="tool", operation=current["name"])
                    return ToolMessage(content=error.tool_result(), name=current["name"],
                                       tool_call_id=current["id"], status="error")
            break
        return None

    @staticmethod
    def _tool_message(request, message):
        if not isinstance(message, ToolMessage):
            return message
        # Registry handlers already encoded the full error metadata, including
        # retry counters. Adapt native LangChain tools and framework errors here.
        if (getattr(request.tool, "metadata", None) or {}).get("tool_result") and message.status != "error":
            return message
        result = ToolResult.from_message(message)
        return message.model_copy(update={
            "content": result.encode(), "status": "error" if result.error else "success",
        })

    @staticmethod
    def _tool_span(request):
        # Only installed names are safe to log. Unknown names can contain model output.
        return span("tool", name=getattr(request.tool, "name", "unknown"),
                    readOnly=bool((getattr(request.tool, "metadata", None) or {}).get("read_only")))

    @staticmethod
    def _outcome(message, metrics):
        context = current_run()
        if context and context.trace and isinstance(message, ToolMessage):
            result = ToolResult.from_message(message)
            if result.error:
                metrics.update(status=result.status, errorCode=result.error.code.value)
        return message

    def wrap_tool_call(self, request: Any, handler: Callable) -> Any:
        with self._tool_span(request) as metrics:
            message = self._duplicate_in_batch(request)
            if message is None:
                self._before_tool(request)
                # Checkpoint completed tools even if cancellation arrives during the call.
                message = self._tool_message(request, handler(request))
            return self._outcome(message, metrics)

    async def awrap_tool_call(self, request: Any, handler: Callable) -> Any:
        with self._tool_span(request) as metrics:
            message = self._duplicate_in_batch(request)
            if message is None:
                self._before_tool(request)
                message = self._tool_message(request, await handler(request))
            return self._outcome(message, metrics)


def build_model(*, thinking: bool, timeout: float) -> ReasoningDeepSeek:
    api_key = (
        os.getenv("DEEPSEEK_API_KEY", "").strip()
        or os.getenv("OPENAI_API_KEY", "").strip()
    )
    if not api_key:
        raise ApplicationError(make_error(ErrorCode.CONFIGURATION_ERROR, source="model"))
    model_name = (
        os.getenv("DEEPSEEK_MODEL", "").strip()
        or os.getenv("OPENAI_MODEL", "").strip()
        or "deepseek-chat"
    )
    base_url = (
        os.getenv("DEEPSEEK_BASE_URL", "").strip()
        or os.getenv("OPENAI_BASE_URL", "").strip()
        or "https://api.deepseek.com"
    )
    extra_body = None
    if thinking:
        extra_body = {"thinking": {"type": "enabled"}, "reasoning_effort": "low"}
    return ReasoningDeepSeek(
        model=model_name,
        api_key=api_key,
        api_base=base_url,
        timeout=timeout,
        max_retries=0,
        stream_usage=True,
        extra_body=extra_body,
    )


def compile_agent(
    *,
    model: ChatDeepSeek,
    tools: list[BaseTool],
    system_prompt: str,
    budget: BudgetMiddleware,
    checkpointer: BaseCheckpointSaver,
    store: BaseStore,
    memory_middleware: list[AgentMiddleware],
    planning: AgentMiddleware | None = None,
) -> CompiledStateGraph:
    confirm = ApprovalMiddleware(
        interrupt_on={
            "add_note": {
                "allowed_decisions": ["approve", "reject"],
                "description": _describe_add_note,
            }
        }
    )
    return create_agent(
        model=model,
        tools=tools,
        system_prompt=system_prompt,
        # Inspect the final prompt after plan/memory additions at the budget boundary.
        middleware=([planning, *memory_middleware, budget, confirm] if planning
                    else [budget, *memory_middleware, confirm]),
        checkpointer=checkpointer,
        store=store,
        state_schema=SessionState,
    )


def approval_message(name: str, arguments: str) -> str:
    if name != "add_note":
        return f"即将调用 {name}：{arguments}"
    try:
        data = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    title = str(data.get("title") or "").strip() or "（无标题）"
    body = str(data.get("body") or "").strip() or "（无正文）"
    return f"MCP 工具 add_note 会写入一条笔记。\n标题：{title}\n正文：{body}"


def rejected_message(name: str) -> str:
    return make_error(ErrorCode.USER_REJECTED, source="approval", operation=name).tool_result()


def _describe_add_note(tool_call: dict[str, Any], _state: Any, _runtime: Any) -> str:
    arguments = json.dumps(tool_call.get("args") or {}, ensure_ascii=False)
    return approval_message(str(tool_call.get("name") or "add_note"), arguments)


def _reasoning_of(message: AIMessage) -> str:
    extra = message.additional_kwargs or {}
    value = extra.get("reasoning_content")
    if isinstance(value, str) and value:
        return value
    content = message.content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "reasoning":
            text = block.get("reasoning") or block.get("text") or ""
            if isinstance(text, str) and text:
                parts.append(text)
    return "".join(parts)


def _record_usage(
    response: ModelResponse | AIMessage | BaseMessage, tracker: LimitTracker | None
) -> None:
    if tracker is None:
        return
    messages: list[Any]
    if isinstance(response, ModelResponse):
        messages = list(response.result)
    else:
        messages = [response]
    for message in messages:
        usage = getattr(message, "usage_metadata", None) or {}
        prompt = int(usage.get("input_tokens") or 0)
        completion = int(usage.get("output_tokens") or 0)
        if prompt or completion:
            tracker.record_usage(prompt_tokens=prompt, completion_tokens=completion)


def _thinking_unsupported(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None)
    if status not in (400, 404, 422):
        return False
    text = str(exc).lower()
    return (
        "thinking" in text or "reasoning_effort" in text or "reasoning_content" in text
    )
