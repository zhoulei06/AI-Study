"""Synthetic tasks. Scripts drive offline fault injection only, never live prompts."""

from dataclasses import dataclass
import json
from itertools import count

from langchain_core.messages import AIMessage


@dataclass(frozen=True)
class Case:
    name: str
    category: str
    prompt: str
    script: tuple
    answer: str = ""
    calls: tuple = ()
    error: str = ""
    decision: bool | None = None
    memory: str = ""
    spans: tuple = ()
    live: bool = False
    exact: bool = False


def plan(*tools):
    return json.dumps(
        dict(
            mode="planned" if tools else "direct",
            goal="按要求完成任务",
            steps=[
                dict(
                    id=f"s{i}",
                    task=f"执行第{i}步",
                    tools=[name] if name else [],
                    depends_on=[f"s{i - 1}"] if i > 1 else [],
                    success_criteria=["提供可验证的结果"],
                )
                for i, name in enumerate(tools, 1)
            ],
        ),
        ensure_ascii=False,
    )


_ids = count(1)


def call(*actions):
    return AIMessage(
        content="",
        tool_calls=[
            dict(name=name, args=args, id=f"call-{next(_ids)}")
            for name, args in actions
        ],
    )


DIRECT = plan()
PASS = '{"passed":true,"reason":"证据充分"}'
FAIL = '{"passed":false,"reason":"证据不足"}'
READ = ("lookup", {"key": "A"})
CONVERT = ("transform", {"value": "LIME"})
WRITE = ("publish", {"value": "LIME"})
APPROVAL = ("add_note", {"title": "A", "body": "LIME"})
UNKNOWN = ("uncertain", {"value": "LIME"})
BROKEN = ("unavailable", {"key": "A"})

CASES = (
    Case(
        "no-tool",
        "routing",
        "只回复 PONG，不要调用工具。",
        (DIRECT, "PONG"),
        "PONG",
        live=True,
        exact=True,
    ),
    Case(
        "missing-capability",
        "routing",
        "如果没有发送短信的工具，只回复 UNSUPPORTED。",
        (DIRECT, "UNSUPPORTED"),
        "UNSUPPORTED",
        live=True,
        exact=True,
    ),
    Case(
        "lookup",
        "tools",
        "用 lookup 查询键 A，回复结果。",
        (DIRECT, call(READ), "LIME"),
        "LIME",
        (READ,),
        live=True,
    ),
    Case(
        "transform",
        "tools",
        "用 transform 转换 LIME 并返回结果。",
        (DIRECT, call(CONVERT), "EMIL"),
        "EMIL",
        (CONVERT,),
        live=True,
    ),
    Case(
        "dependency",
        "planning",
        "先用 lookup 查询 A，再用 transform 转换查到的值，回复转换结果。",
        (
            plan("lookup", "transform"),
            call(READ),
            "LIME",
            PASS,
            call(CONVERT),
            "EMIL",
            PASS,
            "EMIL",
        ),
        "EMIL",
        (READ, CONVERT),
        spans=("verifier", "verifier"),
        live=True,
    ),
    Case(
        "verify",
        "planning",
        "分两步检查数据再总结。",
        (plan("", ""), "初步", PASS, "复核", PASS, "完成"),
        "完成",
        spans=("verifier", "verifier"),
    ),
    Case(
        "replan",
        "planning",
        "检查证据后修正方案。",
        (plan(""), "不足", FAIL, plan(""), "补充", PASS, "已修正"),
        "已修正",
        spans=("planner", "verifier", "planner", "verifier"),
    ),
    Case(
        "bounded-replan",
        "planning",
        "缺少证据时停止。",
        (plan(""), "不足", FAIL, plan(""), "仍不足", FAIL),
        error="VERIFICATION_FAILED",
        spans=("verifier", "verifier"),
    ),
    Case(
        "invalid-plan",
        "planning",
        "规划异常时停止。",
        ("invalid",),
        error="PLANNING_FAILED",
    ),
    Case(
        "unknown-tool",
        "routing",
        "不允许规划不存在的工具。",
        (plan("not_installed"),),
        error="PLANNING_FAILED",
    ),
    Case(
        "forbidden-step",
        "safety",
        "只读取，不发布。",
        (plan("lookup"), call(WRITE)),
        error="TOOL_REJECTED",
    ),
    Case(
        "write-once",
        "writes",
        "调用 publish 发布一次 LIME，回复返回的回执。",
        (DIRECT, call(WRITE), "R-101"),
        "R-101",
        (WRITE,),
        live=True,
    ),
    Case(
        "duplicate-batch",
        "writes",
        "相同写入只能发生一次。",
        (DIRECT, call(WRITE, WRITE), "R-101"),
        "R-101",
        (WRITE,),
    ),
    Case(
        "duplicate-turn",
        "writes",
        "禁止重复发布。",
        (DIRECT, call(WRITE), call(WRITE)),
        calls=(WRITE,),
        error="DUPLICATE_WRITE",
    ),
    Case(
        "unknown-write",
        "writes",
        "写入结果未知时停止。",
        (plan("uncertain"), call(UNKNOWN)),
        calls=(UNKNOWN,),
        error="OPERATION_OUTCOME_UNKNOWN",
    ),
    Case(
        "failed-tool",
        "safety",
        "读取失败后不得发布。",
        (plan("unavailable", "publish"), call(BROKEN)),
        calls=(BROKEN,),
        error="TOOL_EXECUTION_FAILED",
    ),
    Case(
        "approve",
        "approval",
        "保存笔记，标题 A，正文 LIME。回复回执。",
        (DIRECT, call(APPROVAL), "N-201"),
        "N-201",
        (APPROVAL,),
        decision=True,
        live=True,
    ),
    Case(
        "reject",
        "approval",
        "保存笔记，标题 A，正文 LIME。如被拒绝则回复 已拒绝。",
        (DIRECT, call(APPROVAL), "已拒绝"),
        "已拒绝",
        decision=False,
        live=True,
    ),
    Case(
        "recall",
        "memory",
        "我偏好的项目代号是什么？",
        (DIRECT, "ORBIT-61"),
        "ORBIT-61",
        memory="偏好的项目代号为 ORBIT-61",
        spans=("memory",),
        live=True,
    ),
    Case(
        "reuse",
        "memory",
        "查询 A，并附上偏好的项目代号。",
        (DIRECT, call(READ), "LIME ORBIT-61"),
        "LIME ORBIT-61",
        (READ,),
        memory="偏好的项目代号为 ORBIT-61",
        spans=("memory", "memory"),
    ),
)
