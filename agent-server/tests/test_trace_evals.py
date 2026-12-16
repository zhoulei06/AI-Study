"""Trace isolation, timing and the offline evaluation contract."""

import io
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from langchain_core.messages import AIMessage

from agent.cancellation import RunCancelled
from agent.limits import AgentLimits, LimitTracker
from agent.runtime.context import RunContext, bind_run
from agent.runtime.retry import (
    RetryPolicy,
    call_with_retry,
    mark_model_output,
    reserve_model_attempt,
)
from agent.runtime.trace import RunTrace, span
from evals.cases import CASES
from evals.harness import evaluate
from evals.run import main


def context(trace):
    return RunContext(LimitTracker(AgentLimits(), "test"), "thread", trace=trace)


class TraceTests(unittest.TestCase):
    def test_parallel_runs_and_cancellation_are_isolated_and_bounded(self):
        def collect(index):
            trace = RunTrace(max_spans=2)
            with bind_run(context(trace)):
                with self.assertRaises(RunCancelled):
                    with span("planner", steps=index):
                        with span("model"):
                            raise RunCancelled()
                with span("tool"):
                    pass
            self.assertEqual(trace.dropped, 1)
            self.assertEqual([s["parentId"] for s in trace.spans], [None, 1])
            self.assertTrue(all(s["status"] == "cancelled" for s in trace.spans))
            self.assertEqual(trace.spans[0]["attributes"]["steps"], index)
            return trace.id

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(len(set(pool.map(collect, range(12)))), 12)

    def test_model_usage_and_first_token_without_response_content(self):
        trace = RunTrace()

        def operation():
            mark_model_output()
            return AIMessage(
                content="secret",
                usage_metadata=dict(input_tokens=4, output_tokens=3, total_tokens=7),
            )

        with bind_run(context(trace)):
            call_with_retry(
                operation,
                policy=RetryPolicy(),
                label="model",
                before_attempt=reserve_model_attempt,
            )
        metrics = trace.spans[0]["attributes"]
        self.assertEqual((metrics["inputTokens"], metrics["outputTokens"]), (4, 3))
        self.assertGreaterEqual(metrics["firstTokenMs"], 0)
        self.assertNotIn("secret", json.dumps(trace.spans))


class EvalTests(unittest.TestCase):
    def test_all_offline_tasks_run_without_production_dependencies(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            redirect_stdout(io.StringIO()),
            patch("agent.graph.build_model", side_effect=AssertionError),
            patch("agent.loop.PostgresMemory", side_effect=AssertionError),
            patch("agent.loop.McpConnection", side_effect=AssertionError),
        ):
            output = Path(folder) / "report.json"
            self.assertEqual(main(["--output", str(output)]), 0)
            result = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(result["mode"], "offline")
        self.assertEqual(result["total"], len(set(c.name for c in CASES)))
        self.assertEqual(result["passRate"], 1.0)
        self.assertGreater(result["p95Ms"], 0)
        self.assertIsNone(result["meanTokens"])

    def test_bad_answer_and_wrong_arguments_fail_even_if_the_agent_completes(self):
        task = next(c for c in CASES if c.name == "lookup")
        bad = replace(task, answer="wrong", calls=(("lookup", {"key": "B"}),))
        self.assertEqual(evaluate(bad)["failedChecks"], ["answer", "arguments"])
        with patch("evals.run.CASES", [bad]), redirect_stdout(io.StringIO()):
            self.assertEqual(main([]), 1)

    def test_live_cases_do_not_use_the_offline_script(self):
        from evals.harness import ScriptModel

        case = next(c for c in CASES if c.name == "no-tool")
        model = ScriptModel(
            messages=iter(
                [AIMessage(content=case.script[0]), AIMessage(content="wrong")]
            )
        )
        self.assertEqual(evaluate(case, model)["failedChecks"], ["answer"])
