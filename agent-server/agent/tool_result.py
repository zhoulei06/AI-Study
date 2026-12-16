"""The Agent tool wire format. Legacy text and MCP data enter at this boundary."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import Any

from .errors import ErrorCode, ErrorInfo, make_error


@dataclass(frozen=True)
class ToolResult:
    data: Any = None
    error: ErrorInfo | None = None

    @property
    def status(self) -> str:
        if self.error is None:
            return "success"
        return {
            ErrorCode.USER_REJECTED: "rejected",
            ErrorCode.RUN_CANCELLED: "cancelled",
            ErrorCode.OPERATION_OUTCOME_UNKNOWN: "unknown",
        }.get(self.error.code, "failed")

    @classmethod
    def failure(cls, error: ErrorInfo) -> ToolResult:
        if error.outcome_unknown or error.code == ErrorCode.OPERATION_OUTCOME_UNKNOWN:
            error = replace(error, code=ErrorCode.OPERATION_OUTCOME_UNKNOWN,
                            retryable=False, outcome_unknown=True)
        return cls(error=error)

    def encode(self) -> str:
        return json.dumps({
            "ok": self.error is None, "status": self.status, "data": self.data,
            "error": self.error.public() if self.error else None,
            "retryable": bool(self.error and self.error.retryable),
        }, ensure_ascii=False)

    @classmethod
    def parse(cls, raw: Any, *, name: str | None = None, failed: bool = False,
              source: str = "tool") -> ToolResult:
        """Rebuild external errors from known codes. Never forward provider error text."""
        if isinstance(raw, cls):
            return raw
        if isinstance(raw, str):
            if raw.startswith(("用户拒绝了 ", "用户未确认，笔记 ", "User rejected the tool call")):
                return cls.failure(make_error(ErrorCode.USER_REJECTED, operation=name, source=source))
            if raw.lstrip().startswith(("{", "[")):
                try:
                    raw = json.loads(raw)
                except ValueError:
                    pass
        obj = raw if isinstance(raw, dict) else {}
        error = obj.get("error")
        detail = error if isinstance(error, dict) else {}
        status = obj.get("status")
        code = detail.get("code")
        if status == "unknown" or detail.get("outcomeUnknown") is True or obj.get("outcomeUnknown") is True:
            code = ErrorCode.OPERATION_OUTCOME_UNKNOWN
        elif status == "rejected":
            code = ErrorCode.USER_REJECTED
        elif status == "cancelled":
            code = ErrorCode.RUN_CANCELLED
        elif not (failed or error is not None or status in ("failed", "error")
                  or ("ok" in obj and obj["ok"] is not True)):
            return cls(data=obj["data"] if obj.get("ok") is True and "data" in obj else raw)
        try:
            code = ErrorCode(code)
        except ValueError:
            code = ErrorCode.TOOL_EXECUTION_FAILED
        return cls.failure(make_error(code, source=source, operation=name))

    @classmethod
    def from_message(cls, message) -> ToolResult:
        return cls.parse(message.content, name=message.name, failed=message.status == "error")
