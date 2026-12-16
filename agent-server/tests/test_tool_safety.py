"""Exercise real graph routing with deterministic model and in-memory side effects."""

import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from ag_ui.core import RunAgentInput
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver

from agent.adapters.agui.display import _weather_card
from agent.adapters.agui.messages import _approvals
from agent.cancellation import RunCancelled
from agent.errors import ApplicationError, ErrorCode
from agent.history import apply_event, validate_approval
from agent.limits import AgentLimits, LimitTracker
from agent.mcp_client import McpConnection
from agent.runtime.context import RunContext, bind_run
from agent.tools import Tool, ToolRegistry, default_tools
from test_cancellation import make_agent
from test_planning import build, plan, run


def call(name, cid, **args):
    return dict(name=name, id=cid, args=args)


def request(*entries):
    return RunAgentInput(thread_id="t", run_id="r", messages=[], state={}, tools=[],
                         context=[], forwarded_props={}, resume=list(entries))


def decision(cid="c", approved=True, iid="i", status="resolved"):
    return dict(interruptId=iid, status=status, payload=dict(toolCallId=cid, approved=approved))


def send(agent, **kwargs):
    return agent.run_messages([HumanMessage(id="u", content="test")], thread_id="t",
                              on_event=lambda *args: None, **kwargs)


class ResultTests(unittest.TestCase):
    def test_mcp_key_survives_new_run_id_and_changes_on_new_user_turn(self):
        recorded = []
        connection = McpConnection.__new__(McpConnection)

        def capture(name, arguments, **options):
            recorded.append(options)
            return SimpleNamespace(content=[SimpleNamespace(text="saved")], is_error=False)

        connection._client = SimpleNamespace(call_tool=capture)
        connection._call = lambda operation, **kw: operation()
        save = connection._tool_handler("save")
        for message in ("a", "a", "b"):
            context = RunContext(LimitTracker(AgentLimits(), "test"), "t", user_message_id=message)
            with bind_run(context):
                save(title="same")
        self.assertIn("nexus.study/idempotencyKey", recorded[0]["meta"])
        self.assertEqual(recorded[0], recorded[1])
        self.assertNotEqual(recorded[0], recorded[2])

    def test_success_and_weather_card(self):
        registry = default_tools()
        value = json.loads(registry.execute("calculator", '{"expression":"6*7"}'))
        self.assertEqual(value, dict(ok=True, status="success", data="42.0", error=None, retryable=False))
        weather = registry.execute("get_weather", '{"city":"北京"}')
        self.assertEqual(_weather_card("get_weather", weather)["title"], "北京")
        self.assertEqual(_weather_card("get_weather", json.dumps(json.loads(weather)["data"])),
                         _weather_card("get_weather", weather))
        missing = registry.execute("get_weather", '{"city":"no-data"}')
        self.assertEqual(json.loads(missing)["error"]["code"], "NOT_FOUND")
        self.assertIsNone(_weather_card("get_weather", missing))

    def test_legacy_and_remote_failures(self):
        for raw, status in [
            ("用户未确认，笔记 n3「test」仍保留。", "rejected"),
            ('{"error":"private"}', "failed"),
            ('{"ok":false,"error":{"code":"OPERATION_OUTCOME_UNKNOWN"}}', "unknown"),
            ({"ok": False, "status": "rejected"}, "rejected"),
            ({"ok": False, "status": "cancelled"}, "cancelled"),
            ({"ok": "false", "error": {"message": "private"}}, "failed"),
        ]:
            with self.subTest(raw=raw):
                connection = McpConnection.__new__(McpConnection)
                connection._call = lambda *a, **kw: SimpleNamespace(
                    content=[SimpleNamespace(text=raw)], is_error=False,
                    structured_content=raw if isinstance(raw, dict) else None,
                )
                registry = ToolRegistry([Tool("delete", "delete", {}, connection._tool_handler("delete"),
                                              retry_managed=True)])
                wire = registry.execute("delete", "{}")
                self.assertNotIn("private", wire)
                result = json.loads(wire)
                self.assertEqual(result["status"], status)
                self.assertFalse(result["ok"])
                self.assertFalse(result["retryable"])
                self.assertEqual(result["error"]["outcomeUnknown"], status == "unknown")

    def test_write_reserved_before_concurrent_dispatch(self):
        entered, release = threading.Event(), threading.Event()
        calls = []

        def write(**args):
            calls.append(args)
            entered.set()
            release.wait(3)
            return "saved"

        tools = ToolRegistry([Tool("save", "save", {}, write)])
        context = RunContext(LimitTracker(AgentLimits(), "test"), "t")

        def invoke(payload):
            with bind_run(context):
                return json.loads(tools.execute("save", payload))

        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(invoke, '{"x":1,"y":2}')
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(invoke('{"y":2,"x":1}')["error"]["code"], "DUPLICATE_WRITE")
            finally:
                release.set()
            self.assertTrue(first.result()["ok"])
        self.assertEqual(invoke('{"x":1,"y":2}')["error"]["code"], "DUPLICATE_WRITE")
        self.assertEqual(len(calls), 1)
        self.assertTrue(invoke('{"x":2}')["ok"])

    def test_structured_unknown_and_cancelled_writes_are_not_replayed(self):
        for mode in ["unknown", "cancel"]:
            calls = []

            def save():
                calls.append(1)
                if mode == "cancel":
                    raise RunCancelled()
                return {"ok": False, "error": {"code": "OPERATION_OUTCOME_UNKNOWN"}}

            registry = ToolRegistry([Tool("save", "save", {}, save)])
            with bind_run(RunContext(LimitTracker(AgentLimits(), "test"), "t")):
                for _ in range(2):
                    self.assertEqual(json.loads(registry.execute("save", "{}"))["status"], "unknown")
            self.assertEqual(calls, [1])


class GraphSafetyTests(unittest.TestCase):
    def test_planned_failure_stops_before_second_model_or_write(self):
        for raw in ['{"ok":false,"error":{"code":"OPERATION_OUTCOME_UNKNOWN"}}',
                    '{"error":"missing"}', "用户未确认，笔记 n3「test」仍保留。"]:
            calls = []

            @tool
            def save() -> str:
                """Simulate a remote write."""
                calls.append(1)
                return raw

            agent, _ = build([plan(("write", ["save"])),
                              AIMessage(content="", tool_calls=[call("save", "c1")]),
                              AIMessage(content="", tool_calls=[call("save", "c2")])], [save])
            with self.assertRaises(ApplicationError):
                run(agent)
            self.assertEqual(calls, [1])
            task = agent.graph.get_state(agent._config("p")).values["task"]
            self.assertEqual((task["phase"], task["steps"][0]["calls"]), ("failed", 1))

    def test_direct_failure_cannot_switch_to_another_write(self):
        calls = []

        @tool
        def save(value: str) -> str:
            """Record one value."""
            calls.append(value)
            return '{"ok":false,"status":"unknown"}'

        agent = make_agent([AIMessage(content="", tool_calls=[call("save", str(i), value=str(i))])
                            for i in range(2)], [save])
        with self.assertRaises(ApplicationError) as raised:
            send(agent)
        self.assertEqual(raised.exception.error.code, ErrorCode.OPERATION_OUTCOME_UNKNOWN)
        self.assertEqual(calls, ["0"])

    def test_parallel_duplicates_run_once_then_new_user_turn_can_write_again(self):
        calls = []

        @tool
        def save() -> str:
            """Write once."""
            calls.append(1)
            return "saved"

        agent = make_agent([AIMessage(content="", tool_calls=[call("save", "a"), call("save", "b")]),
                            AIMessage(content="done"), AIMessage(content="", tool_calls=[call("save", "c")]),
                            AIMessage(content="done")], [save])
        send(agent)
        self.assertEqual(calls, [1])
        agent.run_messages([HumanMessage(id="u2", content="again")], thread_id="t", on_event=lambda *a: None)
        self.assertEqual(calls, [1, 1])

    def test_duplicate_after_rebuilding_graph_is_blocked(self):
        cancel = threading.Event()
        writes = []

        @tool
        def save() -> str:
            """Write then pause."""
            writes.append(1)
            cancel.set()
            return "done"

        saver = InMemorySaver()
        agent = make_agent([AIMessage(content="", tool_calls=[call("save", "a")])], [save], saver)
        with self.assertRaises(RunCancelled):
            send(agent, cancel_event=cancel)
        restored = make_agent([AIMessage(content="", tool_calls=[call("save", "b")])], [save], saver)
        with self.assertRaises(ApplicationError) as raised:
            send(restored, resume_cancelled=True)
        self.assertEqual(raised.exception.error.code, ErrorCode.DUPLICATE_WRITE)
        self.assertEqual(writes, [1])


class ApprovalTests(unittest.TestCase):
    def test_reject_malformed_or_conflicting_payloads(self):
        for entries in [
            [decision(approved=v)] for v in ("false", "true", 0, 1, None, [], {})
        ] + [[decision(iid="")], [decision(cid=" ")], [decision(status="cancelled")],
             [decision(), decision()], [decision(), decision("b", iid="other")]]:
            with self.subTest(entries=entries), self.assertRaises(ValueError):
                _approvals(request(*entries))
        self.assertEqual(_approvals(request(decision("a"), decision("b", False, status="cancelled"))),
                         {"a": True, "b": False})

    def test_waiting_history_requires_matching_batch_before_claim(self):
        doc = dict(entries=[], messages=[], status="running")
        apply_event(doc, dict(type="RUN_FINISHED", outcome=dict(type="interrupt", interrupts=[
            dict(id="i", toolCallId="a", metadata={"toolCallIds": ["a", "b"]})])))
        for iid, approvals in [(None, {}), ("stale", {"a": True, "b": True}), ("i", {"a": True}),
                               ("i", {"a": True, "x": False})]:
            with self.assertRaises(ValueError):
                validate_approval(doc, iid, approvals)
        validate_approval(doc, "i", {"a": True, "b": False})
        with self.assertRaises(ValueError):
            validate_approval({"status": "completed"}, "i", {"a": True})

    def test_batch_decisions_are_independent_and_one_time(self):
        writes = []

        @tool
        def add_note(title: str, body: str) -> str:
            """Save a note."""
            writes.append(title)
            return "saved"

        calls = [call("add_note", cid, title=cid, body="test") for cid in ("a", "b")]
        agent = make_agent([AIMessage(content="", tool_calls=calls), AIMessage(content="done")], [add_note])
        approval = send(agent).approval
        iid = approval.interrupt_id
        for identity, answers in [("stale", {"a": True, "b": True}), (iid, {"a": True}),
                                  (iid, {"a": "false", "b": True}), (iid, {"a": True, "x": True})]:
            with self.assertRaises(ApplicationError):
                send(agent, approvals=answers, interrupt_id=identity)
            self.assertFalse(writes)
        send(agent, approvals={"b": False, "a": True}, interrupt_id=iid)
        self.assertEqual(writes, ["a"])
        messages = agent.graph.get_state(agent._config("t")).values["messages"]
        rejected = next(m for m in messages if isinstance(m, ToolMessage) and m.tool_call_id == "b")
        self.assertEqual(json.loads(rejected.content)["status"], "rejected")
        with self.assertRaises(ApplicationError):
            send(agent, approvals={"a": True, "b": True}, interrupt_id=iid)
        self.assertEqual(writes, ["a"])
