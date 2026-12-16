"""Bounded, run-local timings. Record only explicit metrics, never payloads."""

from __future__ import annotations

import threading
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone

from ..errors import ErrorCode, normalize_error

_parent = ContextVar("trace_parent", default=None)


def elapsed_ms(start):
    return round((time.perf_counter() - start) * 1000, 3)


class RunTrace:
    def __init__(self, *, max_spans=512):
        self.id = str(uuid.uuid4())
        self.started_at = datetime.now(timezone.utc).isoformat()
        self.start = time.perf_counter()
        self.max_spans = max_spans
        self.spans = []
        self.dropped = 0
        self.lock = threading.Lock()
        self.usage = {}
        self.status = "running"
        self.error_code = None

    def finish(self, status, code=None):
        self.status = status
        self.error_code = code

    def record_usage(self, tracker):
        self.usage = dict(
            model=tracker.model,
            modelCalls=tracker.iterations,
            toolCalls=tracker.tool_calls,
            retries=tracker.retries,
            inputTokens=tracker.prompt_tokens,
            outputTokens=tracker.completion_tokens,
            estimatedCostUsd=round(tracker.cost_usd, 8),
        )

    def document(self, thread_id, run_id, request_id, **metrics):
        with self.lock:
            return dict(
                traceId=self.id,
                threadId=thread_id,
                runId=run_id,
                requestId=request_id,
                startedAt=self.started_at,
                durationMs=elapsed_ms(self.start),
                status=self.status,
                errorCode=self.error_code,
                usage=self.usage,
                droppedSpans=self.dropped,
                spans=list(self.spans),
                **metrics,
            )

    def begin(self, kind, attributes):
        parent = _parent.get()
        with self.lock:
            if len(self.spans) >= self.max_spans:
                self.dropped += 1
                return None
            row = dict(
                spanId=len(self.spans) + 1,
                parentId=parent[1] if parent and parent[0] is self else None,
                kind=kind,
                startMs=elapsed_ms(self.start),
                status="running",
                attributes=attributes,
            )
            self.spans.append(row)
            return row


@contextmanager
def span(kind, **attributes):
    from .context import current_run

    context = current_run()
    trace = context.trace if context else None
    row = trace.begin(kind, attributes) if trace else None
    if row is None:
        yield attributes
        return
    token = _parent.set((trace, row["spanId"]))
    start = time.perf_counter()
    try:
        yield attributes
    except BaseException as exc:
        # Preserve the original exception even for unusual provider exceptions.
        try:
            code = normalize_error(exc, partial=False).code
        except Exception:
            code = ErrorCode.INTERNAL_ERROR
        attributes["errorCode"] = code.value
        attributes["status"] = (
            "cancelled" if code == ErrorCode.RUN_CANCELLED else "failed"
        )
        raise
    finally:
        _parent.reset(token)
        row["durationMs"] = elapsed_ms(start)
        row["status"] = attributes.pop("status", "success")


def record_model_usage(attributes, response):
    """ModelResponse, a single AIMessage, or a continuation chunk."""
    messages = getattr(response, "result", None)
    for message in messages if isinstance(messages, (list, tuple)) else [response]:
        usage = getattr(message, "usage_metadata", None)
        if isinstance(usage, dict):
            for key, field in (
                ("input_tokens", "inputTokens"),
                ("output_tokens", "outputTokens"),
            ):
                if isinstance(usage.get(key), int):
                    attributes[field] = attributes.get(field, 0) + usage[key]
