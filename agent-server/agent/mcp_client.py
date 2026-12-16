"""把 mcp-server 接到 LangGraph Agent 上。

Agent 循环在 LangGraph 里，这里只做 MCP client：

- 用 Streamable HTTP 连接已经在跑的 mcp-server
- 第一次连接时打开 Keycloak 登录页，之后请求带 access token
- 把 MCP tool 转成 Agent 可调用的函数
- resource / prompt 不是模型直接调用的原语，所以各包一层桥接工具

MCP Python SDK 是异步的。图的工具节点是同步的，
所以在后台线程里跑事件循环，工具调用用 run_coroutine_threadsafe 穿过去。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import os
import threading
import time
import uuid
from typing import Any, Callable

from mcp import Client, Implementation
from mcp import types as mcp_types
from mcp.client.streamable_http import streamable_http_client

from .mcp_auth import LoginCallback, MemoryTokenStore, build_http_client, oauth_settings
from .tools import Tool, write_key
from .errors import ErrorCode, make_error
from .runtime.context import current_run
from .runtime.retry import (
    RetryPolicy,
    call_with_retry,
    current_attempt,
    reserve_tool_retry,
)
from .cancellation import RunCancelled, check_cancelled

DEFAULT_MCP_URL = "http://127.0.0.1:8000/mcp"


def _cli_elicit(message: str) -> str:
    print(f"\n{message}", flush=True)
    try:
        answer = input("接受这次 MCP 确认？[y/N] ").strip().lower()
    except EOFError:
        return "cancel"
    return "accept" if answer in {"y", "yes", "接受"} else "decline"


def _block_text(block: Any) -> str:
    text = getattr(block, "text", None)
    if isinstance(text, str):
        return text
    return str(block)


class McpConnection:
    def __init__(self, url: str | None = None):
        self.url = (url or os.getenv("MCP_URL", "").strip() or DEFAULT_MCP_URL).rstrip(
            "/"
        )

        self._closed = False
        self._client: Client | None = None
        self._http: Any | None = None
        self._login: LoginCallback | None = None
        self._username: str | None = None
        self._elicit_waiters: dict[str, asyncio.Future[str]] = {}
        self._on_elicit_ui: Callable[[str, str, str], None] | None = None
        self._elicit_cancel: threading.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ready = threading.Event()
        self._thread = threading.Thread(
            target=self._thread_main, name="mcp-client", daemon=True
        )
        self._thread.start()
        if not self._ready.wait(timeout=5):
            raise RuntimeError("MCP 客户端事件循环没有启动")

        try:
            self._run(self._connect(), timeout=330)
        except RunCancelled:
            self.close()
            raise
        except Exception as exc:
            self.close()
            if _login_failed(exc):
                raise RuntimeError(
                    "MCP 登录没有完成。"
                    f"{exc}\n"
                    "先启动 Keycloak：cd keycloak; docker compose up 。"
                    "浏览器里用 alice/alice（可写）或 bob/bob（只读）登录。"
                ) from exc
            if _connect_failed(exc):
                raise RuntimeError(
                    f"连不上 MCP server {self.url}。"
                    "先在另一个终端启动：cd mcp-server; uv run python -m mcp_server"
                ) from exc
            raise

    def agent_tools(self) -> list[Tool]:
        tools: list[Tool] = []
        for spec in self.remote_tools:
            read_only = (
                getattr(getattr(spec, "annotations", None), "read_only_hint", None)
                is True
            )
            parameters = dict(spec.input_schema)
            parameters.setdefault("type", "object")
            tools.append(
                Tool(
                    name=spec.name,
                    description=spec.description or spec.title or spec.name,
                    parameters=parameters,
                    handler=self._tool_handler(spec.name, read_only=read_only),
                    read_only=read_only,
                    retry_managed=True,
                )
            )
        tools.extend(self._bridge_tools())
        return tools

    @property
    def username(self) -> str | None:
        return self._username

    def startup_summary(self) -> str:
        tool_names = ", ".join(tool.name for tool in self.remote_tools) or "(无)"
        resources = ", ".join(item.uri for item in self.resources) or "(无)"
        templates = ", ".join(item.uri_template for item in self.templates) or "(无)"
        prompts = ", ".join(_prompt_signature(item) for item in self.prompts) or "(无)"
        name = self.server_name or "mcp-server"
        version = getattr(self, "protocol_version", "") or "未知版本"
        who = f"\n  登录用户: {self.username}" if self.username else ""
        return (
            f"MCP {name} 已连接（{self.url}，协议 {version}）{who}\n"
            f"  tools: {tool_names}\n"
            f"  resources: {resources}\n"
            f"  templates: {templates}\n"
            f"  prompts: {prompts}"
        )

    def model_instructions(self) -> str:
        resources = (
            "\n".join(
                f"- {item.uri}：{item.description or item.name}"
                for item in self.resources
            )
            or "- （无）"
        )
        templates = (
            "\n".join(
                f"- {item.uri_template}：{item.description or item.name}"
                for item in self.templates
            )
            or "- （无）"
        )
        prompts = (
            "\n".join(
                f"- {_prompt_signature(item)}：{item.description or item.title or item.name}"
                for item in self.prompts
            )
            or "- （无）"
        )
        server_text = f"\n服务说明：{self.instructions}" if self.instructions else ""
        return f"""已通过 Streamable HTTP 连接 MCP server「{self.server_name or "mcp-server"}」（{self.url}）。{server_text}
MCP tool 已作为函数提供，直接调用。
读 resource 时调用 read_mcp_resource。已知资源：
{resources}
资源模板：
{templates}
取 prompt 模板时调用 get_mcp_prompt，然后按返回的文本继续完成任务。已知模板：
{prompts}"""

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        loop = self._loop
        if loop is None or not loop.is_running():
            return
        try:
            self._run(self._shutdown(), timeout=15, respect_policy=False)
        except Exception:
            pass
        loop.call_soon_threadsafe(loop.stop)
        self._thread.join(timeout=5)

    def _call(self, operation, *, read_only: bool, label: str):
        return call_with_retry(
            lambda: self._run(operation(), timeout=180),
            policy=RetryPolicy.configured("mcp_read", safe=read_only),
            label=label,
            before_attempt=reserve_tool_retry,
        )

    def _tool_handler(self, name: str, *, read_only=False):
        def handler(**arguments: Any) -> Any:
            context = current_run()
            options = {}
            if not read_only and context and context.user_message_id:
                # Request metadata is outside the model's argument schema.
                options["meta"] = {"nexus.study/idempotencyKey": write_key(name, {
                    "thread": context.thread_id, "message": context.user_message_id,
                    "arguments": arguments,
                })}
            result = self._call(
                lambda: self._require_client().call_tool(name, arguments or None, **options),
                read_only=read_only,
                label=f"mcp:{name}",
            )
            if result.is_error:
                return make_error(ErrorCode.TOOL_REJECTED, source="mcp", operation=name).tool_result()
            if getattr(result, "structured_content", None) is not None:
                return result.structured_content
            parts = [_block_text(block) for block in result.content]
            return "\n".join(parts).strip() or "(工具没有返回内容)"

        return handler

    def read_resource(self, uri: str) -> str:
        result = self._call(
            lambda: self._require_client().read_resource(uri),
            read_only=True,
            label="mcp:resource",
        )
        parts = [_block_text(block) for block in result.contents]
        return "\n".join(parts).strip() or "(资源是空的)"

    def get_mcp_prompt(
        self, name: str, arguments: dict[str, Any] | str | None = None
    ) -> str:
        payload = _prompt_arguments(arguments)
        result = self._call(
            lambda: self._require_client().get_prompt(name, payload or None),
            read_only=True,
            label="mcp:prompt",
        )
        lines = []
        if result.description:
            lines.append(result.description)
        for message in result.messages:
            lines.append(f"[{message.role}] {_block_text(message.content)}")
        return "\n".join(lines).strip() or "(prompt 是空的)"

    def _bridge_tools(self) -> list[Tool]:
        resource_hint = (
            ", ".join(item.uri for item in self.resources) or "notes://catalog"
        )
        template_hint = ", ".join(item.uri_template for item in self.templates)
        prompt_hint = ", ".join(_prompt_signature(item) for item in self.prompts)
        uri_description = f"资源地址，例如 {resource_hint}"
        if template_hint:
            uri_description += f"。也可以按模板拼地址：{template_hint}"
        return [
            Tool(
                name="read_mcp_resource",
                description=f"读取已连接 MCP server 的 resource。{uri_description}",
                parameters={
                    "type": "object",
                    "properties": {
                        "uri": {"type": "string", "description": uri_description},
                    },
                    "required": ["uri"],
                },
                handler=self.read_resource,
                read_only=True,
                retry_managed=True,
            ),
            Tool(
                name="get_mcp_prompt",
                description=f"获取 MCP prompt 模板。已知：{prompt_hint}。拿到模板后按其中的要求继续。",
                parameters={
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "prompt 名称"},
                        "arguments": {
                            "type": "object",
                            "description": "模板参数。没有参数时省略，或传空对象",
                            "additionalProperties": {"type": "string"},
                        },
                    },
                    "required": ["name"],
                },
                handler=self.get_mcp_prompt,
                read_only=True,
                retry_managed=True,
            ),
        ]

    async def _connect(self) -> None:
        redirect_uri, client_id = oauth_settings()
        login = LoginCallback(redirect_uri)
        await login.start()
        self._login = login
        store = MemoryTokenStore(client_id, redirect_uri)
        http = build_http_client(self.url, login, store)
        self._http = http
        client = Client(
            streamable_http_client(self.url, http_client=http),
            client_info=Implementation(name="agent-server", version="0.1.0"),
            cache=None,
            read_timeout_seconds=180,
            elicitation_callback=self._on_elicitation,
            # auto：双方都支持时用 2026-07-28。删除确认以 InputRequiredResult 返回，
            # client 收集用户答复后再重试同一次 tools/call。
            mode="auto",
        )
        await client.__aenter__()
        self._client = client
        self._username = store.username
        info = client.server_info
        self.server_name = info.name if info is not None else None
        self.protocol_version = client.protocol_version
        self.instructions = client.instructions
        self.remote_tools = await _collect(client.list_tools, "tools")
        self.resources = await _collect(client.list_resources, "resources")
        self.templates = await _collect(
            client.list_resource_templates, "resource_templates"
        )
        self.prompts = await _collect(client.list_prompts, "prompts")

    async def _shutdown(self) -> None:
        client = self._client
        self._client = None
        if client is not None:
            await client.__aexit__(None, None, None)
        http = self._http
        self._http = None
        if http is not None:
            await http.aclose()
        login = self._login
        self._login = None
        if login is not None:
            await login.close()

    def set_elicit_ui(
        self,
        handler: Callable[[str, str, str], None] | None,
        *,
        cancel_event: threading.Event | None = None,
    ) -> None:
        """网页一轮对话期间，把 MCP elicitation 推到页面上。"""
        self._on_elicit_ui = handler
        self._elicit_cancel = cancel_event

    def resolve_elicit(self, elicit_id: str, action: str) -> bool:
        loop = self._loop
        if loop is None or action not in {"accept", "decline", "cancel"}:
            return False

        async def _set() -> bool:
            future = self._elicit_waiters.get(elicit_id)
            if future is None or future.done():
                return False
            future.set_result(action)
            return True

        return bool(self._run(_set(), timeout=5))

    def cancel_pending_elicit(self) -> None:
        loop = self._loop
        if loop is None:
            return

        async def _cancel() -> None:
            for future in list(self._elicit_waiters.values()):
                if not future.done():
                    future.set_result("cancel")

        try:
            self._run(_cancel(), timeout=5)
        except Exception:
            return

    async def _on_elicitation(
        self,
        _context: Any,
        params: mcp_types.ElicitRequestParams,
    ) -> mcp_types.ElicitResult | mcp_types.ErrorData:
        if getattr(params, "mode", None) == "url":
            return mcp_types.ErrorData(
                code=mcp_types.INVALID_REQUEST,
                message="这个演示只处理表单确认",
            )
        elicit_id = str(uuid.uuid4())
        loop = asyncio.get_running_loop()
        future: asyncio.Future[str] = loop.create_future()
        self._elicit_waiters[elicit_id] = future
        handler = self._on_elicit_ui
        message = str(getattr(params, "message", "") or "MCP server 请求确认")
        try:
            if self._elicit_cancel is not None and self._elicit_cancel.is_set():
                action = "cancel"
            elif handler is None:
                action = await asyncio.to_thread(_cli_elicit, message)
            else:
                handler(elicit_id, message, "start")
                if (
                    self._elicit_cancel is not None
                    and self._elicit_cancel.is_set()
                    and not future.done()
                ):
                    future.set_result("cancel")
                action = await asyncio.wait_for(future, timeout=150)
                handler(elicit_id, message, "end")
        except asyncio.TimeoutError:
            action = "cancel"
        finally:
            self._elicit_waiters.pop(elicit_id, None)
        if action == "accept":
            return mcp_types.ElicitResult(action="accept", content={})
        if action == "decline":
            return mcp_types.ElicitResult(action="decline")
        return mcp_types.ElicitResult(action="cancel")

    def _require_client(self) -> Client:
        if self._client is None:
            raise RuntimeError("MCP 连接已经关闭")
        return self._client

    def _run(self, coro: Any, timeout: float = 60, *, respect_policy=True) -> Any:
        loop = self._loop
        if loop is None:
            coro.close()
            raise RuntimeError("MCP 客户端事件循环没有启动")
        context = current_run() if respect_policy else None
        attempt = current_attempt() if respect_policy else None
        if attempt is not None:
            try:
                check_cancelled(attempt.stop_event)
            except BaseException:
                coro.close()
                raise
            timeout = min(timeout, attempt.timeout)
        if context is not None:
            try:
                context.check()
            except BaseException:
                coro.close()
                raise
            timeout = min(timeout, context.tracker.remaining_seconds())
        deadline = time.monotonic() + timeout
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        try:
            while True:
                # Preserve a completed result even when cancellation arrived
                # at the same time; replaying a completed write would be unsafe.
                if future.done():
                    return future.result()
                if attempt is not None:
                    check_cancelled(attempt.stop_event)
                if context is not None:
                    context.check()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        "MCP 调用超时；远端操作结果可能未知，请核对后再重试"
                    )
                try:
                    return future.result(timeout=min(remaining, 0.1))
                except concurrent.futures.TimeoutError:
                    # result() can also raise the coroutine's own TimeoutError.
                    if future.done():
                        raise
        except BaseException:
            future.cancel()
            raise

    def _thread_main(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._ready.set()
        self._loop.run_forever()
        self._loop.close()


async def _collect(list_page: Any, field: str) -> list[Any]:
    items: list[Any] = []
    cursor = None
    for _ in range(10):
        page = await list_page(cursor=cursor)
        items.extend(getattr(page, field))
        cursor = page.next_cursor
        if not cursor:
            return items
    return items


def _login_failed(exc: BaseException) -> bool:
    pending = [exc]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if type(current).__name__ in {
            "OAuthFlowError",
            "OAuthTokenError",
            "OAuthRegistrationError",
            "TimeoutError",
        }:
            return True
        pending.extend(getattr(current, "exceptions", ()))
        if current.__cause__ is not None:
            pending.append(current.__cause__)
        if current.__context__ is not None:
            pending.append(current.__context__)
    return False


def _connect_failed(exc: BaseException) -> bool:
    pending = [exc]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if type(current).__name__ in {
            "ConnectError",
            "ConnectTimeout",
            "ConnectionRefusedError",
        }:
            return True
        pending.extend(getattr(current, "exceptions", ()))
        if current.__cause__ is not None:
            pending.append(current.__cause__)
        if current.__context__ is not None:
            pending.append(current.__context__)
    return False


def _prompt_signature(prompt: Any) -> str:
    if not prompt.arguments:
        return prompt.name
    parts = [arg.name if arg.required else f"{arg.name}?" for arg in prompt.arguments]
    return f"{prompt.name}({', '.join(parts)})"


def _prompt_arguments(arguments: dict[str, Any] | str | None) -> dict[str, str]:
    if arguments is None or arguments == "":
        return {}
    if isinstance(arguments, str):
        import json

        parsed = json.loads(arguments or "{}")
        if not isinstance(parsed, dict):
            raise ValueError("prompt arguments 必须是 JSON 对象")
        arguments = parsed
    return {str(key): str(value) for key, value in arguments.items()}
