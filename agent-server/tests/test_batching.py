"""Run-scoped retrieval and durable, ordered stream delivery without external models."""

import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

from ag_ui.core import (
    ActivitySnapshotEvent, ReasoningMessageContentEvent, RunErrorEvent,
    TextMessageContentEvent, ToolCallArgsEvent, ToolCallResultEvent,
)

from agent.history import HistoryRecorder
from agent.limits import AgentLimits, LimitTracker
from agent.memory.context_builder import ContextBuilder
from agent.runtime.context import RunContext, bind_run


def delta(text="x"):
    return TextMessageContentEvent(message_id="a", delta=text)


class BatchingTests(unittest.TestCase):
    def setUp(self):
        self.commits = []
        self.delivered = []
        self.history = Mock()

        def record(owner, thread_id, events, *, generation_id):
            self.assertEqual((owner, thread_id, generation_id), ("owner", "thread", "run"))
            first = sum(map(len, self.commits)) + 1
            self.commits.append(events)
            return list(range(first, first + len(events)))

        self.history.record.side_effect = record
        self.recorder = HistoryRecorder(
            self.history, "owner", "thread", "run", lambda event, seq: self.delivered.append((seq, event))
        )

    def test_thousand_deltas_commit_in_32_batches_with_individual_ids(self):
        for i in range(1000):
            self.recorder.emit(delta(str(i)))
        self.assertEqual(len(self.delivered), 992)
        self.recorder.flush()
        self.assertEqual(list(map(len, self.commits)), [32] * 31 + [8])
        self.assertEqual([(seq, event.delta) for seq, event in self.delivered],
                         [(i + 1, str(i)) for i in range(1000)])
        self.assertFalse(self.recorder.dirty.is_set())

    def test_control_events_commit_preceding_deltas_immediately(self):
        boundaries = [
            ActivitySnapshotEvent(message_id="q", activity_type="mcp-confirm", content={"id": "q"}),
            ToolCallResultEvent(message_id="m", tool_call_id="c", content="ok", role="tool"),
            RunErrorEvent(message="failed"),
        ]
        for i, boundary in enumerate(boundaries):
            self.recorder.emit(delta())
            self.recorder.emit(ReasoningMessageContentEvent(message_id="r", delta="thinking"))
            self.recorder.emit(ToolCallArgsEvent(tool_call_id="c", delta="{}"))
            self.assertEqual(len(self.delivered), 4 * i)
            self.recorder.emit(boundary)
            self.assertEqual(self.delivered[-1], (4 * (i + 1), boundary))
        self.assertEqual(list(map(len, self.commits)), [4, 4, 4])

    def test_failed_or_stale_commit_never_publishes_or_retries(self):
        for outcome in (RuntimeError("database unavailable"), []):
            history = Mock()
            history.record.side_effect = [outcome]
            publish = Mock()
            recorder = HistoryRecorder(history, "owner", "thread", "run", publish)
            recorder.emit(delta())
            with self.assertRaises(RuntimeError):
                recorder.flush()
            with self.assertRaises(RuntimeError):
                recorder.emit(delta())
            recorder.flush()
            publish.assert_not_called()
            history.record.assert_called_once()

    def test_concurrent_timer_and_callback_preserve_commit_order(self):
        with ThreadPoolExecutor(max_workers=5) as pool:
            def append(i):
                self.recorder.emit(delta(str(i)))
                if i % 3 == 0:
                    self.recorder.flush()

            list(pool.map(append, range(100)))
        self.recorder.flush()
        committed = [row["delta"] for batch in self.commits for row in batch]
        self.assertCountEqual(committed, map(str, range(100)))
        self.assertEqual([(seq, event.delta) for seq, event in self.delivered],
                         list(enumerate(committed, 1)))


def context():
    return RunContext(LimitTracker(AgentLimits(), "test"), "thread")


class RetrievalCacheTests(unittest.TestCase):
    def test_reuse_candidates_but_reapply_budget_and_isolate_users_and_runs(self):
        alice, bob = Mock(), Mock()
        alice.search.return_value = [SimpleNamespace(text="喜欢简短回答", similarity=0.9)]
        bob.search.return_value = []
        a, b = ContextBuilder(alice), ContextBuilder(bob)
        with bind_run(context()):
            for _ in range(5):
                self.assertIn("喜欢简短回答", a.build(" query "))
            self.assertEqual(a.build("query", max_tokens=3), "")
            alice.search.assert_called_once_with("query", limit=8)
            self.assertEqual(b.build("query"), "")
            self.assertEqual(b.build("query"), "")
            bob.search.assert_called_once()
            self.assertEqual(a.build("ignored", max_tokens=0), "")
            self.assertEqual(a.build(" "), "")
            a.build("another")
            self.assertEqual(alice.search.call_count, 2)
        with bind_run(context()):
            a.build("query")
        self.assertEqual(alice.search.call_count, 3)
        a.build("query")
        self.assertEqual(alice.search.call_count, 4)

    def test_exceptions_are_not_cached(self):
        repository = Mock()
        repository.search.side_effect = [TimeoutError(), []]
        builder = ContextBuilder(repository)
        with bind_run(context()):
            with self.assertRaises(TimeoutError):
                builder.build("question")
            self.assertEqual(builder.build("question"), "")
            self.assertEqual(repository.search.call_count, 2)

    def test_parallel_misses_share_one_lookup(self):
        repository = Mock()
        repository.search.return_value = []
        builder, run = ContextBuilder(repository), context()
        barrier = threading.Barrier(4)

        def lookup(_):
            with bind_run(run):
                barrier.wait(timeout=3)
                return builder.build("same")

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(lookup, range(4))), [""] * 4)
        repository.search.assert_called_once()
