# 跟着一次请求读懂 Nexus Agent

[首次启动](../README.md) · [架构、目录与数据表](../项目架构与目录说明.md) · [规划细节](planner-workflow.md) · [错误协议](error-contract.md)

建议先拿一个能重复运行的例子看执行图，再看网页如何驱动这张图。文中的链接定位到当前源码，后续行号变化时可按旁边的类名或函数名搜索。

## 1. 先抓住两个循环

假设用户要「先查 A，再把查到的值反转」。有两类不同的决策。

- **步骤之间**由程序调度。规划模型提出查值和反转两个步骤。程序检查依赖，在第一步通过验证之前，第二步不能运行。
- **步骤内部**由模型决定是否调用工具。模型给出工具名和参数，程序执行并把结果交还模型。模型可以继续调用工具，也可以交出这一步的结果。

两层逻辑由同一个 [`compile_agent`](../agent-server/agent/graph.py#L320) 编译进 LangGraph。LangChain 的 `create_agent` 提供模型与工具循环，项目通过 middleware 钩子添加规划、记忆、限额和审批。Planner、Executor、Verifier 共用已配置的对话模型，职责和输入不同。

```mermaid
flowchart TD
    U[新用户消息] --> P[Planner 生成并校验计划]
    P -->|direct| D[常规模型与工具循环]
    D --> A[最终回答]
    P -->|planned| S[选择第一个依赖已满足的步骤]
    S --> M[模型只看到当前步骤允许的工具]
    M -->|合法工具请求| T[检查预算和审批后执行工具]
    T -->|工具证据| M
    M -->|提交步骤结果| V[检查证据并调用 Verifier]
    V -->|通过且还有步骤| S
    V -->|全部通过| F[关闭工具并汇总]
    F --> A
    V -->|验证未通过且允许重规划| R[保留成功步骤并替换剩余计划]
    R --> S
    V -->|缺少必要证据或无法重规划| E[停止并报告错误]
    T -->|失败或拒绝或结果未知| E
```

这是正常运行的简图。默认开启规划，简单问题也会先路由一次。`direct` 仍能调用工具，只跳过分步验证和汇总。设置 `PLANNER_ENABLED=false` 后才跳过 Planner。审批、取消和恢复会从已保存的状态继续，详见第 5 节。

## 2. 跟一次可复现的执行

按[首次启动指南](../README.md)装好 Agent 依赖后，在仓库根目录执行。可在 IDE 中选择 `agent-server/.venv` 解释器，以 `agent-server` 为工作目录、`evals.run` 为模块、`--case dependency` 为参数调试。

```powershell
Push-Location agent-server
uv run --locked python -m evals.run --case dependency --case reject
Pop-Location
```

打开 [`dependency` 的输入和预设响应](../agent-server/evals/cases.py#L106)，对照 [`evaluate`](../agent-server/evals/harness.py#L115)。测试用 `ScriptModel` 按顺序返回预设内容，[`fixtures`](../agent-server/evals/harness.py#L39) 提供的工具会实际运行。[`EvalAgent`](../agent-server/evals/harness.py#L90) 复用生产的图编译和 `run_messages`，换用内存检查点和模拟记忆，跳过真实记忆入队。网页、OAuth 和数据库不在这次测试范围内。

| 模拟模型调用 | 发生了什么 | 推荐断点与观察值 |
| --- | --- | --- |
| 1 | Planner 生成两个步骤，s2 依赖 s1 | [`before_agent`](../agent-server/agent/planning/middleware.py#L55) 看 `plan.steps`，[`_schedule`](../agent-server/agent/planning/middleware.py#L273) 看 `current_step_id` 变为 `s1` |
| 2 | 模型请求 `lookup(key="A")`，工具返回 `LIME` | [`_request`](../agent-server/agent/planning/middleware.py#L109) 看 `allowed`，[`_dispatch`](../agent-server/agent/tools.py#L171) 看 `arguments` 和 `raw` |
| 3、4 | 执行器交出 `LIME`，Verifier 判定通过 | [`after_model`](../agent-server/agent/planning/middleware.py#L180) 看 `step.result` 和 `evidence`，[`verify`](../agent-server/agent/planning/service.py#L103) 看 `passed` |
| 5 | s2 得到上一步的结果，调用 `transform(value="LIME")` | 回到 `_request`，对比 `completed_results` 和变更后的工具列表 |
| 6、7 | 步骤结果为 `EMIL`，第二次验证通过 | 在 `_schedule` 看两个 `status` 都为 `succeeded`，`phase` 转为 `finalizing` |
| 8 | 模型根据已验证的结果输出 `EMIL` | 在 `_request` 看 `tools=[]`，再到 [`_run`](../agent-server/agent/loop.py#L398) 看最终的 `AgentResult.text` |

报告中 `dependency` 应为 `modelCalls=8`、`toolCalls=2`。这 8 次来自 1 次规划、每步各 2 次执行器调用和 1 次验证、最后 1 次汇总。报告列出检查结果，具体的 `LIME` 和 `EMIL` 可在断点里看到。真实模型的拆步和调用次数可能不同。网页默认工具里没有这两个评测专用函数。

读 [`_schedule`](../agent-server/agent/planning/middleware.py#L273) 时，先看它如何筛选下一步。

```python
completed = {s.id for s in task.steps if s.status == "succeeded"}
ready = next(
    (
        s
        for s in task.steps
        if s.status == "pending" and set(s.depends_on) <= completed
    ),
    None,
)
```

这里的 `<=` 是集合的子集判断。s2 的依赖集合是 `{"s1"}`，只有 s1 通过验证并进入 `completed`，s2 才能被选中。外层 `next(..., None)` 每次只选第一个满足条件的步骤，因此即使两步互不依赖，调度也是串行的。

再看 [`reject`](../agent-server/evals/cases.py#L221)。第一次运行在 `add_note` 前暂停，测试把 `approved=false` 对应的决定送回同一检查点。报告应为 `approval` 检查通过，`toolCalls=0`。这个例子说明模型**提出调用**和函数**实际执行**之间隔着审批。

## 3. 切换到网页，追踪一条消息

启动网页后发送「请用 calculator 计算 23*17」。打开浏览器网络面板，找到 `POST /agent`。调试时先记下 `threadId` 和 `runId`，再沿下表查找。

| 顺序 | 代码入口 | 为什么这样实现 |
| --- | --- | --- |
| 启动 | [`lifespan`](../agent-server/agent/server.py#L56) → [`Agent._build`、`attach_mcp`、`_install_graph`](../agent-server/agent/loop.py#L127) | 先恢复历史，再并行加载本地 Agent 与 MCP。登录成功后重新组装含远端工具的图，更新记忆所属用户 |
| 提问 | [`send`、`execute`](../front/src/hooks/useAgentChat.ts#L210) → [`runFetch`](../front/src/lib/runStream.ts#L112) | React 把用户消息交给 AG-UI 的 `HttpAgent`，一次生成分配一个新的运行 ID |
| 接收 | [`agent_endpoint`](../agent-server/agent/server.py#L207) → [`_to_agent_messages`、`_approvals`](../agent-server/agent/adapters/agui/messages.py#L15) | FastAPI 解析输入，区分新问题、审批、继续。服务端保存的消息是后续执行依据 |
| 认领 | [`RunService.claim`](../agent-server/agent/application/runs.py#L31) → [`ConversationHistory.begin_run`](../agent-server/agent/history.py#L203) | 先取进程执行锁，再锁定会话行，检查重复请求和审批状态，保存用户消息及运行状态。冲突在开启流之前返回 409 |
| 执行 | [`work`](../agent-server/agent/server.py#L294) → [`RunService.execute`](../agent-server/agent/application/runs.py#L50) → [`Agent.run_messages`](../agent-server/agent/loop.py#L245) | 为本轮分配预算、取消信号和事件出口，从 checkpoint 读取图状态，决定传入新消息还是恢复指令 |
| 跑图 | [`_consume`](../agent-server/agent/loop.py#L449) → [`_consume_protocol`](../agent-server/agent/loop.py#L581) → [`prepare_stream`](../agent-server/agent/adapters/agui/__init__.py#L30) | 网页默认用 `astream_events` 驱动图，转换成 AG-UI 事件。模型若请求计算，会经过下节的工具调用链 |
| 回显 | [`HistoryRecorder.flush`](../agent-server/agent/history.py#L340) → [`EventChannel`](../agent-server/agent/adapters/agui/streaming.py#L10) → [`applyEvent`](../front/src/hooks/useAgentChat.ts#L61) → [`ChatTranscript`](../front/src/components/ChatTranscript.tsx) | 把事件和展示历史一起提交后，再按序号流式推送。页面逐步更新文本、工具结果、计划卡片 |
| 收尾 | [`_remember`](../agent-server/agent/loop.py#L605) → [`work` 的终态处理](../agent-server/agent/server.py#L311) → [`RunService.release`](../agent-server/agent/application/runs.py#L86) | 正常回答提交后台记忆任务。服务端发出成功、中断或错误事件，最后尝试保存链路并释放执行锁 |

**命令行从哪里接入？** [`main.py`](../agent-server/main.py#L47) → [`Agent.chat`](../agent-server/agent/loop.py#L230) → `_run` → `_consume`。CLI 使用同步观察逻辑，在终端确认工具调用。它与网页共享图、工具和记忆代码，跳过 HTTP、网页展示历史与 SSE。每次启动 CLI 都生成新的 `thread_id`。

### 调试时区分这几个 ID

| 标识 | 何时保持相同 | 用来查什么 |
| --- | --- | --- |
| `threadId` / `thread_id` | 同一会话 | 会话历史和图检查点 |
| `runId` / `run_id` | 同一次运行及其断线重连 | 本轮事件、取消目标和执行链路。继续生成或回复图审批会开新 run |
| `task.id` | 同一用户目标，包括重新规划 | 计划卡片。重规划增加 `version`，新问题创建新任务 |
| `messageId` | 同一条逻辑消息，文本续写沿用 | 把新片段追加到已有回答 |
| `interruptId`、`toolCallId` | 同一审批批次、批次内的单个调用 | 将用户决定精确匹配到待执行动作 |
| `eventSeq` | 每个 run 单独递增 | 快照已经包含哪些事件，下一次从哪里补发 |

## 4. 模型、规划和工具怎样衔接

### 4.1 看模型究竟收到了什么

1. [`SYSTEM_PROMPT`](../agent-server/agent/loop.py) 给出基础行为，连接 MCP 后再拼入远端工具说明。[`build_model`](../agent-server/agent/graph.py#L289) 创建 DeepSeek 客户端并关闭 SDK 内层重试。
2. [`PlanningService._plan`](../agent-server/agent/planning/service.py#L55) 提供目标、近期上下文和工具目录。`_structured` 按 JSON Schema 要求响应，再用 Pydantic 解析。[`Plan.validate_dependencies`](../agent-server/agent/planning/schemas.py#L30) 要求每一步只能依赖已经出现的 ID，因而可以同时排除前向引用和环。服务层另查步数和工具名。
3. [`PlanningMiddleware._request`](../agent-server/agent/planning/middleware.py#L109) 组装当前步骤及已完成结果，按白名单裁剪工具。[`MemoryContextMiddleware._request`](../agent-server/agent/memory/context_builder.py#L99) 加入摘要与相关记忆。默认规划模式下可在 [`BudgetMiddleware._request`](../agent-server/agent/graph.py#L136) 检查合并后的 `request.system_message`、`messages`、`tools`。
4. [`after_model`](../agent-server/agent/planning/middleware.py#L180) 再检查实际返回的工具名。若需要工具却没有证据，直接失败。证据齐全才把步骤结果、成功条件和工具记录送去验证。验证未通过时，只有本步没尝试写入、仍有重规划额度才允许替换剩余步骤。重规划禁止引入写工具。

可以把第 2 节的用例名换成 [`replan` 和 `bounded-replan`](../agent-server/evals/cases.py#L134)。默认只能重规划一次，后者预期得到 `VERIFICATION_FAILED`。评测通过意味着程序按预期停止。

### 4.2 从 calculator 学会读一个工具

以模型生成的 `{"name":"calculator","args":{"expression":"23*17"}}` 为例，这里省略了调用 ID 等字段。

| 位置 | 输入与输出 |
| --- | --- |
| [`default_tools`](../agent-server/agent/tools.py#L217) | 声明可见的名称、说明、参数结构、处理函数和只读标记。该工具要求 `expression` 字符串 |
| [`_langchain_tool`](../agent-server/agent/tools.py#L150) | 包装成 LangChain `StructuredTool`，将 `read_only` 等属性放入 metadata，供预算、调度和重试读取 |
| [`_before_tool`](../agent-server/agent/graph.py#L214) → [`_invoke_tool`](../agent-server/agent/tools.py#L197) | 检查取消与预算、记录用户消息 ID。只读调用进入分发，写调用先登记去重键 |
| [`_dispatch`](../agent-server/agent/tools.py#L171) → [`calculator`](../agent-server/agent/tools.py#L67) | 调用处理函数。计算器用 AST 递归求值，只接受支持的数字与运算符，返回字符串 `391.0` |
| [`ToolResult.parse`](../agent-server/agent/tool_result.py#L42) → [`_tool_message`](../agent-server/agent/graph.py#L244) | 统一成功、失败、拒绝及结果未知等状态。工具结果按调用 ID 回到消息列表，供下一次模型调用使用 |

想单独验证这一段，可以在仓库根目录运行下面的命令。它直接调用注册后的工具，不经过模型、图调度、预算检查或数据库。

```powershell
Push-Location agent-server
uv run --locked python -c "from agent.tools import default_tools; tools = {t.name: t for t in default_tools().langchain_tools()}; print(tools['calculator'].invoke({'expression': '23*17'}))"
Pop-Location
```

对照 [`ToolResult.encode`](../agent-server/agent/tool_result.py#L34)，可以看到函数返回值被放进了 `data`，执行状态和错误则有单独字段。

```json
{"ok": true, "status": "success", "data": "391.0", "error": null, "retryable": false}
```

新增只读工具时，可照着 `calculator` 实现函数，并在 `default_tools` 注册参数和处理函数。用 [工具测试](../agent-server/tests/test_tool_safety.py) 验证错误结果。写工具还要分别设计权限、审批和重复提交处理，单独设置 `read_only=False` 不会自动弹出确认框。

## 5. 远端笔记为何有两种确认

先跟登录和发现过程。[`LoginCallback`](../agent-server/agent/mcp_auth.py#L67) 接收 Keycloak 回调，[`McpConnection._connect`](../agent-server/agent/mcp_client.py#L293) 建立 Streamable HTTP 会话并列出工具、资源和提示模板。[`agent_tools`](../agent-server/agent/mcp_client.py#L103) 把远端能力转换到相同的工具注册表。笔记服务的 [`verify_token`](../mcp-server/src/mcp_server/auth.py#L35) 校验令牌并把 realm 角色映射成读写权限。即使页面同意操作，服务端仍会执行 [`_require_write`](../mcp-server/src/mcp_server/server.py#L123)。

| 比较项 | 新增笔记 `add_note` | 删除笔记 `delete_note` |
| --- | --- | --- |
| 谁在等 | [`ApprovalMiddleware`](../agent-server/agent/graph.py#L111) 在工具执行前中断图 | [笔记服务](../mcp-server/src/mcp_server/server.py#L161) 在工具交互中发起确认，[`_on_elicitation`](../agent-server/agent/mcp_client.py#L378) 等待用户决定 |
| 页面送回什么 | [`answer`](../front/src/hooks/useAgentChat.ts#L264) 用新 run 提交 `POST /agent`，`resume[]` 每个调用一项 | [`answerMcp`](../front/src/hooks/useAgentChat.ts#L304) 提交 `POST /agent/elicit`，继续原工具交互 |
| 如何继续 | [`_decisions`](../agent-server/agent/loop.py#L669) 核对审批批次和调用 ID，构造 `Command(resume=...)` 恢复检查点 | [`resolve_elicit`](../agent-server/agent/mcp_client.py#L349) 完成进程内等待的 Future，进程重启会丢失该等待 |

**为什么恢复时要区分用户消息 ID 和运行 ID？** 审批回复开启新 run，原写操作仍属于同一个用户请求。[`_check_tool_calls`](../agent-server/agent/graph.py#L87) 检查本轮已有工具结果，[`_tool_handler`](../agent-server/agent/mcp_client.py#L199) 用会话、用户消息、工具名和参数生成稳定幂等键。笔记服务的 [`_write_once`](../mcp-server/src/mcp_server/server.py#L84) 按用户和键复用成功回执。回执与笔记都在内存中，重启后会清空。写入结果未知时，应先查询实际结果。

## 6. 为什么要存这么多份数据

| 想解决的问题 | 存在哪里 | 代码如何读写 |
| --- | --- | --- |
| 刷新后如何恢复聊天页面 | `chat_conversations` | [`apply_event`](../agent-server/agent/history.py#L33) 把事件转成可展示的文本、卡片、计划和审批状态 |
| 断线期间漏了什么 | `agent_run_events` | [`record`](../agent-server/agent/history.py#L243) 同事务更新展示快照和事件序号，[`replay_events`](../agent-server/agent/server.py#L437) 补发 |
| 图还要从哪一步继续 | LangGraph checkpoint | [`SessionState`](../agent-server/agent/memory/short_term.py#L27) 保存消息、摘要和任务。[`PostgresSessions`](../agent-server/agent/memory/short_term.py#L99) 提供持久化检查点 |
| 新会话能否记住用户偏好 | `agent_memory_jobs` 和带向量索引的 Store | [`MemoryWorker.process`](../agent-server/agent/memory/jobs.py#L129) 异步处理，[`MemoryRepository`](../agent-server/agent/memory/long_term.py#L47) 按用户保存 |
| 哪一步最慢或出错 | `agent_run_traces` | [`RunTrace`](../agent-server/agent/runtime/trace.py#L21) 收集阶段、耗时和用量，[`TracePanel`](../front/src/components/TracePanel.tsx) 展示时间线 |
| 用户明确保存的学习笔记 | MCP 进程的 `_libraries` | [`_library`](../mcp-server/src/mcp_server/server.py#L114) 按登录用户初始化，生命周期独立于聊天数据库 |

以「以后请用中文回答」为例，当前会话可以直接看到这条消息。[`ShortTermMiddleware`](../agent-server/agent/memory/short_term.py#L66) 在允许压缩时才把较旧内容替换为摘要，执行步骤和最终汇总时跳过压缩以保留证据。页面历史仍保留原文。

跨会话则要经过另一条路径。后台从已完成问答中[提取候选](../agent-server/agent/memory/extractor.py#L31)，[审核类型、敏感信息和置信度](../agent-server/agent/memory/policy.py#L20)，[按主题去重或更新](../agent-server/agent/memory/resolver.py#L12)。下次提问时 [`ContextBuilder`](../agent-server/agent/memory/context_builder.py#L43) 先查相似候选，再按阈值和剩余预算选择。任务有延迟，且每次检索都要筛选，因此刷新后看见消息并不能证明已写入长期记忆。

## 7. 断流、取消、报错时跟哪段代码

- **页面断流**。[`runEvents`](../front/src/lib/runStream.ts#L59) 按序号去重，从当前游标用 GET 补发。同一次运行不重发 POST，避免重复执行工具。服务端每 75 毫秒检查待写增量，累计 32 条或遇到非增量事件时立即提交。只能补发已提交的内容。
- **主动取消**。[`stop`](../front/src/hooks/useAgentChat.ts#L287) 发送当前 `runId`，[`cancel_conversation`](../agent-server/agent/server.py#L166) 设置信号，[`CancellationCallback`](../agent-server/agent/cancellation.py#L38) 和工具边界检查信号。已完成的外部写入无法通过取消撤回。
- **点击继续**。[`resume`](../front/src/hooks/useAgentChat.ts#L279) 以新 run 携带 `resumeOf`。[`run_messages`](../agent-server/agent/loop.py#L245) 在图有待执行任务时恢复图。若是可续写的回答前缀，[`_continue_answer`](../agent-server/agent/loop.py#L339) 先查检查点有无完整答案，有则补后缀，否则用未绑定工具的模型续写。
- **超时或报错**。[`isolated_run`](../agent-server/agent/runtime/context.py#L68) 把预算、取消信号等绑定到当前运行，[`LimitTracker`](../agent-server/agent/limits.py) 在调用前预留额度。[`retry.py`](../agent-server/agent/runtime/retry.py#L250) 检查错误类型、剩余时间及是否已开始输出。模型已输出分片或工具可能写入时，自动重放会造成重复，因而受限。
- **定位错误**。先看浏览器收到的是 HTTP 错误还是流内的 `RUN_ERROR`。从 [`normalize_error`](../agent-server/agent/errors.py#L159) 跟到 [HTTP 处理器](../agent-server/agent/api/errors.py) 或 [AG-UI 转换器](../agent-server/agent/adapters/agui/errors.py)，再到 [前端错误解析](../front/src/lib/errors.ts)。结合请求参考号和执行链路定位失败阶段。

## 8. 改动后用什么验证

| 修改点 | 优先阅读的回归用例 |
| --- | --- |
| 计划、步骤依赖、验证或预算 | [规划测试](../agent-server/tests/test_planning.py)、[离线用例](../agent-server/evals/cases.py) |
| 审批、并发写入、跨运行去重 | [工具安全](../agent-server/tests/test_tool_safety.py)、[MCP 回执](../mcp-server/tests/test_decisions.py) |
| 计划卡片、步骤草稿过滤 | [协议测试](../agent-server/tests/test_protocol.py)、[前端计划测试](../front/tests/plans.test.mjs) |
| 刷新、断流、取消与恢复 | [批量提交](../agent-server/tests/test_batching.py)、[取消](../agent-server/tests/test_cancellation.py)、[前端补发](../front/tests/runStream.test.mjs) |
| 记忆任务、历史和检查点 | [PostgreSQL 集成测试](../agent-server/tests/test_persistence.py)、[历史接口](../agent-server/tests/test_history.py) |
| 重试、错误与链路记录 | [模型重试](../agent-server/tests/test_model_retry.py)、[错误](../agent-server/tests/test_errors.py)、[链路与评测](../agent-server/tests/test_trace_evals.py) |

完整测试命令见 [CI](../.github/workflows/ci.yml)。Agent 全量单元与集成测试用到 PostgreSQL，离线评测可独立运行。阅读实现边界时先看[当前架构](../项目架构与目录说明.md)，[生产化方案](agent-production-plan.md)还包含待实施内容。
