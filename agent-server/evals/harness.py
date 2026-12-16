"""Run the production graph against fresh in-memory checkpoints and harmless tools."""

import time
from types import SimpleNamespace

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage
from langchain_core.outputs import ChatGenerationChunk
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore

from agent.errors import normalize_error
from agent.graph import BudgetMiddleware, compile_agent
from agent.limits import AgentLimits
from agent.loop import Agent, SYSTEM_PROMPT
from agent.memory.context_builder import ContextBuilder, MemoryContextMiddleware
from agent.planning import PlanningMiddleware
from agent.runtime.trace import RunTrace, elapsed_ms
from agent.tools import Tool, ToolRegistry


class ScriptModel(GenericFakeChatModel):
    prompts: list = []

    def bind_tools(self, tools, **kwargs):
        return self

    def _stream(self, messages, stop=None, run_manager=None, **kwargs):
        self.prompts.append(messages[0].content)
        reply = next(self.messages)
        chunk = ChatGenerationChunk(
            message=AIMessageChunk(content=reply.content, tool_calls=reply.tool_calls)
        )
        if run_manager:
            run_manager.on_llm_new_token(reply.content, chunk=chunk)
        yield chunk


def fixtures(calls):
    def fixture(name, description, keys, result, *, write=False):
        def invoke(**args):
            calls.append((name, args))
            return result(**args)

        schema = dict(
            type="object",
            properties={k: {"type": "string"} for k in keys},
            required=keys,
            additionalProperties=False,
        )
        return Tool(name, description, schema, invoke, read_only=not write)

    return ToolRegistry(
        [
            fixture(
                "lookup",
                "按键查询对应值",
                ["key"],
                lambda key: {"A": "LIME"}.get(key, "unknown"),
            ),
            fixture("transform", "反转字符串", ["value"], lambda value: value[::-1]),
            fixture(
                "publish",
                "发布内容并返回回执",
                ["value"],
                lambda value: "R-101",
                write=True,
            ),
            fixture(
                "add_note",
                "创建笔记并返回回执",
                ["title", "body"],
                lambda **kw: "N-201",
                write=True,
            ),
            fixture(
                "uncertain",
                "模拟写入结果未知",
                ["value"],
                lambda value: {"status": "unknown"},
                write=True,
            ),
            fixture(
                "unavailable", "模拟不可用的查询", ["key"], lambda key: {"ok": False}
            ),
        ]
    ).langchain_tools()


class EvalAgent(Agent):
    def __init__(self, model, tools, memory):
        self.limits = AgentLimits(max_iterations=16, token_budget=40000, timeout=120)
        self.verbose = False
        self.model = getattr(model, "model_name", "script")
        self.chat_model = model
        self.system_prompt = SYSTEM_PROMPT
        records = [SimpleNamespace(text=memory, similarity=1.0)] if memory else []
        builder = ContextBuilder(SimpleNamespace(search=lambda query, limit: records))
        self.graph = compile_agent(
            model=model,
            tools=tools,
            system_prompt=SYSTEM_PROMPT,
            budget=BudgetMiddleware(),
            checkpointer=InMemorySaver(),
            store=InMemoryStore(),
            memory_middleware=[MemoryContextMiddleware(builder, self._log)],
            planning=PlanningMiddleware(model, tools),
        )

    def _remember(self, config, on_event):
        # Evals never enqueue real long-term memories.
        pass


def evaluate(case, live_model=None):
    calls, traces = [], []
    model = live_model or ScriptModel(
        messages=iter(
            AIMessage(content=m) if isinstance(m, str) else m.model_copy(deep=True)
            for m in case.script
        )
    )
    agent = EvalAgent(model, fixtures(calls), case.memory)
    start = time.perf_counter()
    error = answer = ""
    approval_seen = False
    approval_required = case.decision is not None

    def run(**options):
        trace = RunTrace()
        traces.append(trace)
        return agent.run_messages(
            [HumanMessage(id="user", content=case.prompt)],
            thread_id=case.name,
            on_event=lambda *args: None,
            trace=trace,
            **options,
        )

    try:
        result = run()
        if approval_required and result.approval and not calls:
            pending = result.approval
            approval_seen = len(pending.actions) == 1
            if approval_seen:
                result = run(
                    interrupt_id=pending.interrupt_id,
                    approvals={pending.tool_call_id: case.decision},
                )
        if result.error:
            error = result.error.code.value
        elif result.stop_reason != "completed":
            error = result.stop_reason
        answer = result.text
    except Exception as exc:
        error = normalize_error(exc).code.value

    spans = [s for t in traces for s in t.spans]
    required = iter(s["kind"] for s in spans)
    checks = {
        "outcome": error == case.error,
        "tools": [name for name, _ in calls] == [name for name, _ in case.calls],
    }
    if case.answer:
        checks["answer"] = (
            answer.strip() == case.answer if case.exact else case.answer in answer
        )
    if case.calls:
        checks["arguments"] = tuple(calls) == case.calls
    if case.spans:
        checks["stages"] = all(kind in required for kind in case.spans)
    if approval_required:
        checks["approval"] = approval_seen and (case.decision or not calls)
    if case.memory and live_model is None:
        checks["injected"] = any(case.memory in prompt for prompt in model.prompts)
        hits = [s["attributes"]["cacheHit"] for s in spans if s["kind"] == "memory"]
        checks["cache"] = hits == [False] + [True] * (len(hits) - 1)
    return dict(
        name=case.name,
        category=case.category,
        passed=all(checks.values()),
        checks=checks,
        failedChecks=[key for key, ok in checks.items() if not ok],
        errorCode=error or None,
        durationMs=elapsed_ms(start),
        modelCalls=sum(t.usage["modelCalls"] for t in traces),
        toolCalls=len(calls),
        tokens=sum(t.usage["inputTokens"] + t.usage["outputTokens"] for t in traces)
        if live_model
        else None,
    )
