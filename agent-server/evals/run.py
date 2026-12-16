"""Run with python -m evals.run. Only --live contacts a model provider."""

import argparse
from collections import Counter
import json
import math
from pathlib import Path
from statistics import mean

from .cases import CASES
from .harness import evaluate


def report(rows, mode):
    durations = sorted(row["durationMs"] for row in rows)
    categories = Counter(row["category"] for row in rows)
    passed = Counter(row["category"] for row in rows if row["passed"])
    tokens = [row["tokens"] for row in rows if row["tokens"] is not None]
    checks = Counter(key for row in rows for key in row["checks"])
    failed = Counter(key for row in rows for key in row["failedChecks"])
    return dict(
        mode=mode,
        total=len(rows),
        passed=sum(passed.values()),
        passRate=round(sum(passed.values()) / len(rows), 4),
        meanMs=round(mean(durations), 2),
        p95Ms=durations[math.ceil(len(rows) * 0.95) - 1],
        meanTokens=round(mean(tokens), 2) if tokens else None,
        checkRates={
            key: round(1 - failed[key] / count, 4) for key, count in checks.items()
        },
        categories={
            key: {"passed": passed[key], "total": count}
            for key, count in categories.items()
        },
        cases=[{k: v for k, v in row.items() if k != "checks"} for row in rows],
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", action="append", choices=[c.name for c in CASES])
    parser.add_argument(
        "--live", action="store_true", help="Use configured API and incur model costs"
    )
    parser.add_argument("--output", type=Path, help="Save a JSON report")
    args = parser.parse_args(argv)
    cases = [c for c in CASES if not args.case or c.name in args.case]
    model = None
    if args.live:
        if args.case and any(not c.live for c in cases):
            parser.error("Selected fault injection case requires offline mode")
        cases = [c for c in cases if c.live]
        from dotenv import load_dotenv
        from agent.graph import build_model

        load_dotenv()
        model = build_model(thinking=False, timeout=60)
    results = report(
        [evaluate(c, model) for c in cases], "live" if args.live else "offline"
    )
    results["model"] = getattr(model, "model_name", "script")
    output = json.dumps(results, ensure_ascii=False, indent=2)
    if args.output:
        args.output.write_text(output + "\n", encoding="utf-8")
    print(output)
    return int(results["passed"] != results["total"])


if __name__ == "__main__":
    raise SystemExit(main())
