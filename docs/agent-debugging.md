# Nexus Agent 断点调试手册

**从网页发消息，先选 03。** 如果还要读写学习笔记，选 04。只想跟代码、暂时没有模型密钥时，从 01 开始。

**想让每一步自动打印，同时让程序继续运行？** 跳到[第 8 节 Logpoint 日志断点](#8-logpoint-日志断点)。先用 01 的五个日志点跑一次，找到异常步骤后再加普通断点。

[首次安装与启动](../README.md) · [源码导读](agent-code-walkthrough.md) · [技术架构](../项目架构与目录说明.md) · [项目调试配置](../.vscode/launch.json)

| 运行和调试下拉框 | 入口 | 需要启动什么 | 建议先看 |
| --- | --- | --- | --- |
| 03 网页后端（真实模型，关闭 MCP） | `agent.server` | PostgreSQL、Agent、前端 | 第 1–3 节，从网页追到模型、工具、SSE 和记忆 |
| 04 网页后端（真实模型，启用 MCP） | `agent.server` | 03 的服务加上 Keycloak 和 MCP | 第 4 节，授权、读写、两种确认 |
| 01 离线调试 Agent 规划 | `evals.run --case dependency` | 只需 Agent 的 Python 环境 | 第 5 节，逐步验证工具依赖 |
| 02 离线调试拒绝审批 | `evals.run --case reject` | 同 01 | 第 6 节，验证拒绝后没有写入 |

以下按 Windows、PowerShell 和 VS Code 默认快捷键编写。命令块都从仓库根目录执行。真实聊天可能产生模型费用，01 和 02 使用预设响应。

## 1. 用 03 跑通第一次网页调试

### 1.1 准备编辑器和依赖

1. 在编辑器中打开整个仓库，例如 `D:\work\AI Study`。左侧应能同时看到 `.vscode`、`agent-server` 和 `front`。只打开 `agent-server` 会漏掉根目录的调试配置。
2. 确认已启用 Python（`ms-python.python`）和 Python Debugger（`ms-python.debugpy`）。[launch.json](../.vscode/launch.json) 指定的解释器是 `agent-server/.venv/Scripts/python.exe`，工作目录是 `agent-server`。
3. 首次拉代码请先完成[启动指南](../README.md)第 1、3 节的依赖安装和密钥配置。检查 `agent-server/.env` 中的 `DEEPSEEK_API_KEY`。要跟踪规划流程，保留默认的 `PLANNER_ENABLED=true` 和 `AGUI_ADAPTER=langgraph`。

### 1.2 启动数据库

启动 Docker 引擎，在 PowerShell 中执行以下命令。已经启动过数据库时可以直接检查第二行。

```powershell
docker compose -f agent-server/docker-compose.yml up -d
docker compose -f agent-server/docker-compose.yml exec -T postgres pg_isready -U study -d study
```

等到显示 `accepting connections`。模式 03 关闭了笔记工具，聊天历史、执行检查点和长期记忆仍依赖 PostgreSQL。

### 1.3 设置断点，启动调试中的 Agent

第一轮只设以下三个断点。在代码行号左侧单击，或将光标放在该行按 `F9`。后文所有链接都标有文件和行号，代码变动后可按函数名定位。

| 顺序 | 点击位置 | 此时能直接查看的变量 |
| --- | --- | --- |
| ① 请求入口 | [server.py:208](../agent-server/agent/server.py#L208) · `agent_endpoint` | `run_input.thread_id`、`run_input.run_id`、`run_input.messages` |
| ② 规划结果 | [planning/middleware.py:71](../agent-server/agent/planning/middleware.py#L71) · `before_agent` | `user.content`、`plan.mode`、`plan.goal`、`plan.steps` |
| ③ 本轮结果 | [server.py:309](../agent-server/agent/server.py#L309) · `work` | `result.stop_reason`、`result.text`、`result.usage`、`result.error` |

按 `Ctrl+Shift+D` 打开 **Run and Debug（运行和调试）**，在左上角绿色三角旁的下拉框选择 **03 网页后端（真实模型，关闭 MCP）**，按 `F5`。底部 **Breakpoints** 只管理已设断点和异常暂停选项。

**F5 已经启动了 8010 后端。** 不要再执行 `uv run python -m agent.server`。如果已有手动启动的后端，先在它的终端按 `Ctrl+C`，再按 `F5`。

### 1.4 检查就绪状态，启动前端

另开终端检查[健康接口](http://127.0.0.1:8010/health)。

```powershell
Invoke-RestMethod 'http://127.0.0.1:8010/health' | ConvertTo-Json -Depth 6
```

03 预期为 `agent.status=ready`、`mcp.status=disabled`。首次加载本地向量模型可能需要下载文件。顶层 `status=ok` 时历史接口已能响应，仍要等 `agent.status` 变为 `ready` 再发消息。

```powershell
Set-Location front
pnpm dev
```

保持前端终端运行，打开 [聊天页](http://127.0.0.1:5173)。前端通过 [conversationApi.ts](../front/src/lib/conversationApi.ts#L3) 默认连接 `http://127.0.0.1:8010/agent`。

### 1.5 发出第一条消息

打开浏览器开发者工具的 Network（网络），筛选 `agent`。在网页新建会话，发送以下内容。

> 请调用 calculator 计算 23*17，告诉我计算结果。

1. 停在 ① 时，点开浏览器的 `POST /agent`，在请求体中找 `threadId` 和 `runId`。切回编辑器，在 Debug Console（调试控制台）输入 `run_input.run_id`，应与前端的 `runId` 一致。
2. 按 `F5` 到 ②，输入 `plan.mode`。如果是 `direct`，`plan.steps` 为空，模型仍然可以调用工具。想看工具参数，可在继续前加上 [tools.py:182](../agent-server/agent/tools.py#L182)。
3. 每次按 `F5` 运行到下一个断点。若调用了计算器，工具断点处的 `raw` 应为字符串 `"391.0"`。到 ③ 后检查 `result.text` 与 `result.stop_reason`，正常完成时后者为 `"completed"`。
4. **最后再按一次 `F5`**，让后端发出结束事件并释放运行锁。回到页面核对答案 **391**，打开「执行链路」查看本轮走过的节点。只有答案正确还不能证明调用了计算器，应同时检查工具记录。

暂停时网页可能一直显示生成中，这是预期现象。不要重复发送。结束整次后端调试才按 `Shift+F5`。

## 2. 按执行阶段加断点

第一轮走通后，每次选一组断点。调试器通常停在当前行执行**之前**。例如 [middleware.py:70](../agent-server/agent/planning/middleware.py#L70) 正准备请求 Planner，此时可以看 `history`。到第 71 行已有 `plan`，要看包含当前步骤的 `task` 则等到第 80 行。

### 2.1 从 React 到图输入

浏览器端在开发者工具的 Sources（源代码）中按文件名查找 TypeScript 源码并设置断点。Python 的 `F5` 配置只调试后端进程。前端也暂停时，先让浏览器继续执行，请求才能到达后端。

| 阶段 | 断点 | 观察内容 |
| --- | --- | --- |
| 发送消息 | [useAgentChat.ts:260](../front/src/hooks/useAgentChat.ts#L260) · `send` | `content`、`id`、`activeId`，区分消息 ID 和会话 ID |
| 创建运行 | [useAgentChat.ts:221](../front/src/hooks/useAgentChat.ts#L221) · `execute` | `generationId` 成为本次 `runId`。审批或继续时再看 `parameters` |
| 发起 HTTP | [runStream.ts:119](../front/src/lib/runStream.ts#L119) · `runFetch` | `url`、`threadId`、`runId`、`init.body`，核对地址是否指向调试中的 Agent |
| 区分操作 | [server.py:238](../agent-server/agent/server.py#L238) · `agent_endpoint` | `owner`、`approvals`、`interrupt_id`、`resume_of`。新问题一般没有审批或续写参数 |
| 认领运行 | [application/runs.py:43](../agent-server/agent/application/runs.py#L43) · `claim` | `thread_id`、`run_id`、`persisted["messages"]`。此时已完成历史校验 |
| 交给 Agent | [application/runs.py:66](../agent-server/agent/application/runs.py#L66) · `execute` | `messages`、`claim.run_id`、`continuing`、`claim.persisted["partial"]` |
| 读取检查点 | [loop.py:278](../agent-server/agent/loop.py#L278) · `run_messages` | `stored`、`snapshot.next`、`snapshot.interrupts`、`snapshot.values.get("task")`，对比首轮和第二轮 |
| 确认图输入 | [loop.py:330](../agent-server/agent/loop.py#L330) · `run_messages` | 新问题通常是含 `messages` 的字典，图审批恢复是 `Command`，恢复待执行节点可能为 `None` |

### 2.2 规划、记忆、模型与工具

可以逐次发送「你好，请用一句话介绍自己」「请调用 calculator 计算 23*17」「先查询北京和上海的天气，再用计算器求两地温差，最后给出出行建议」。天气为演示数据。真实模型自行选择路由和工具，要稳定复现两个步骤请用 01。

| 阶段 | 断点 | 观察内容 |
| --- | --- | --- |
| 规划或验证的原始响应 | [planning/service.py:38](../agent-server/agent/planning/service.py#L38) · `_structured` | `purpose` 区分 `planner` 和 `verifier`，`content` 是校验前的响应 |
| 计划初始化 | [planning/middleware.py:80](../agent-server/agent/planning/middleware.py#L80) · `before_agent` | `task.id`、`task.phase`、`task.current_step_id`、`task.steps` |
| 依赖调度 | [planning/middleware.py:283](../agent-server/agent/planning/middleware.py#L283) · `_schedule` | `completed`、`ready.id if ready else None`。首次从第 79 行进入，先停在这里，再回到第 80 行 |
| 当前步骤工具 | [planning/middleware.py:162](../agent-server/agent/planning/middleware.py#L162) · `_request` | `step.tools`、`[t.name for t in allowed]`，对比步骤声明与实际可见工具 |
| 短期摘要 | [memory/short_term.py:68](../agent-server/agent/memory/short_term.py#L68) · `before_model` | `state.get("summary")`、`len(state["messages"])`，执行和汇总阶段会跳过压缩 |
| 长期记忆注入 | [memory/context_builder.py:105](../agent-server/agent/memory/context_builder.py#L105) · `_request` | `summary`、`remaining`、`memories`，首次查询为空也正常 |
| 主模型输入 | [graph.py:153](../agent-server/agent/graph.py#L153) · `BudgetMiddleware._request` | `request.system_message`、`request.messages`、`request.tools`、`size`、`remaining`。此处可看加入计划和记忆后的输入 |
| 主模型输出 | [graph.py:186](../agent-server/agent/graph.py#L186) · `_after` | `message.content`、`getattr(message, "tool_calls", [])`。有工具请求时核对名称、参数、调用 ID |
| 工具实际执行 | [tools.py:173](../agent-server/agent/tools.py#L173) → [tools.py:182](../agent-server/agent/tools.py#L182) · `_dispatch` | 先看 `tool.name`、`arguments`、`tool.retry_managed`，再看返回的 `raw`。本地工具和远端工具都会经过这里 |
| 步骤验证 | [planning/middleware.py:214](../agent-server/agent/planning/middleware.py#L214) · `after_model` | `step.result`、`evidence`、`tools`、`verification.passed`、`verification.reason` |
| 重新规划 | [planning/middleware.py:229](../agent-server/agent/planning/middleware.py#L229) → [第 232 行](../agent-server/agent/planning/middleware.py#L232) | 先看 `wrote`、`task.replans`、`completed`，再看新 `plan.steps`。写入已尝试或额度耗尽时不会走这里 |

`direct` 会跳过步骤调度、逐步验证与最终汇总。正常的 `planned` 路径中，`task.phase` 依次为 `executing → finalizing → completed`。同一步中模型可以多次请求工具，因此模型断点会重复命中。

### 2.3 回答如何回到页面

模型输出过程中就会产生事件。历史写入、网络推送和后台任务可能在不同线程交错执行。用同一个 `runId` 对照，不必期待每个断点只停一次。

| 阶段 | 断点 | 观察内容 |
| --- | --- | --- |
| 图事件转发 | [loop.py:598](../agent-server/agent/loop.py#L598) · `consume` | `event.type`、`context.run_id`。只想看工具结果时给该行添加条件 `event.type == "TOOL_CALL_RESULT"` |
| 提交事件批次 | [history.py:350](../agent-server/agent/history.py#L350) · `flush` | `self.run_id`、`[r["type"] for r in rows]`、`sequences`。事件序号来自数据库提交结果 |
| SSE 发送 | [server.py:414](../agent-server/agent/server.py#L414) · `event_stream` | `prefix`、`sequence`、`event.type`，浏览器原始流中的事件 ID 为 `runId:seq` |
| 页面渲染 | [useAgentChat.ts:62](../front/src/hooks/useAgentChat.ts#L62) · `applyEvent` | 浏览器中看 `event.type`、`generationId`。文本增量事件还可看 `event.delta` |
| 记忆入队 | [loop.py:613](../agent-server/agent/loop.py#L613) · `_remember` | `user_text`、`assistant_text`、`self.user_id`、`context.run_id`。正常有效问答才会走到这里 |
| 保存运行链路 | [server.py:284](../agent-server/agent/server.py#L284) · `save_trace` | `claim.run_id`、`trace.id`、`recorder.events`、`recorder.commits`。可对照响应头 `X-Trace-ID` |
| 后台记忆处理 | [memory/jobs.py:158](../agent-server/agent/memory/jobs.py#L158) · `process` | `job["run_id"]`、`job["user_id"]`、`candidates`。计算题通常没有长期记忆候选，试试「请记住我喜欢用中文回答」 |

## 3. 专项练习：区分取消、继续与断线重连

在 03 或 04 中请求生成一篇较长的解释，先让程序运行到浏览器出现部分回答，再点「取消」。如有断点暂停，先按 `F5` 让后端处理点击请求。

| 操作 | 对照哪两端 | 判断依据 |
| --- | --- | --- |
| 点击取消 | [前端 stop](../front/src/hooks/useAgentChat.ts#L292) → [server.py:178](../agent-server/agent/server.py#L178) | `body.runId` 应与 `detail["runId"]` 一致，`active` 指向当前运行 |
| 点击继续回答 | [前端 resume](../front/src/hooks/useAgentChat.ts#L284) → [loop.py:278](../agent-server/agent/loop.py#L278) | 同一会话、新 `runId`，`resumeOf` 指向旧运行。看 `resume_cancelled`、`partial`、`snapshot.next` |
| 已有部分文本 | [loop.py:357](../agent-server/agent/loop.py#L357) · `_continue_answer` | 比较 `partial.message_id`、`partial.text` 与 `saved`。优先补齐已保存的后缀，否则重新请求模型续写 |
| 图仍有待执行节点 | [loop.py:312](../agent-server/agent/loop.py#L312) · `run_messages` | 看 `snapshot.next`。此分支会传 `None` 恢复图，执行中的步骤不会直接当作最终回答续写 |
| 生成中刷新或网络断开后恢复 | [runStream.ts:71](../front/src/lib/runStream.ts#L71) → [server.py:450](../agent-server/agent/server.py#L450) | 仍是原 `runId`。比较浏览器的 `cursor` 与后端 `after`，通过 GET 补发，不新建生成请求 |

## 4. 用 04 调试 MCP 笔记、审批和登录

### 4.1 启动顺序

1. 如果 03 正在运行，先按 `Shift+F5` 停掉它。保留数据库和前端。首次启动请先按第 1 节准备依赖和数据库。
2. 启动 Keycloak，第二行可能需要等 realm 导入后重试。预期返回 `http://localhost:8080/realms/study`。

```powershell
docker compose -f keycloak/docker-compose.yml up -d
(Invoke-RestMethod 'http://localhost:8080/realms/study/.well-known/openid-configuration').issuer
```

3. 另开终端运行笔记服务，确认监听 `127.0.0.1:8000`。如果还想在笔记服务进程内暂停，用第 4.3 节的方法代替最后一行。

```powershell
Set-Location mcp-server
uv sync --locked
uv run --locked python -m mcp_server
```

4. 主窗口选择 **04 网页后端（真实模型，启用 MCP）**，按 `F5`。浏览器用演示账号 `alice / alice` 登录。没有弹窗时打开 Agent 终端打印的授权地址。保留回调端口 3030，登录域名用 `localhost`。只读体验可用 `bob / bob`。
5. 重复第 1.4 节的健康检查，确认 `agent.status=ready`、`mcp.status=connected`，核对 `mcp.username`。前端尚未运行时再启动 `pnpm dev`。登录期间可在 [loop.py:165](../agent-server/agent/loop.py#L165) 查看 `user_id` 和 `[t.name for t in mcp_tools]`，按 `F5` 放行后才会完成挂载。

### 4.2 在页面试三条消息

**先读。** 发送「请用 search_notes 搜索 Tool」。在 [mcp_client.py:209](../agent-server/agent/mcp_client.py#L209) 查看 `name`、`arguments`、`read_only`。到 [第 214 行](../agent-server/agent/mcp_client.py#L214) 再看 `result.is_error` 和 `result.content`。这里选用 `search_notes`，直接读 `notes://catalog` 会走资源读取分支。

**再试新增审批。** 发送「请新增笔记，标题为调试练习，正文为 hello」。建议第一遍点拒绝，第二遍重新发送并同意，比较两次是否真正发起远端调用。

| 暂停位置 | 看什么 |
| --- | --- |
| [server.py:317](../agent-server/agent/server.py#L317) | `approval.interrupt_id`、`approval.actions`。当前 run 即将以等待审批结束，先按 `F5` 让页面显示按钮 |
| [前端 answer](../front/src/hooks/useAgentChat.ts#L270) | `approved`、`current.interruptId`、`current.toolCallIds`。新 `POST /agent` 的 `resume[]` 携带决定 |
| [loop.py:307](../agent-server/agent/loop.py#L307) | `interrupt_id`、`decisions`、`snapshot.interrupts`。核对工具调用 ID，下一步构造恢复命令 |
| [mcp_client.py:209](../agent-server/agent/mcp_client.py#L209) | 条件断点 `name == "add_note"`。同意后看 `arguments` 和 `options` 里的幂等键，拒绝后该次新增不应到达此处 |

**最后试删除确认。** 仅对刚才创建的测试笔记操作，按回执里的实际 ID 发送「请删除笔记 nX」。在 [mcp_client.py:400](../agent-server/agent/mcp_client.py#L400) 看 `elicit_id`、`message`，按 `F5` 放行。页面选择拒绝，在 [server.py:195](../agent-server/agent/server.py#L195) 看 `body.id`、`body.action`，再查笔记确认仍在。

新增审批会以新 run 恢复检查点。删除确认通过 `POST /agent/elicit` 继续原工具交互，等待中的 Future 在内存里。重启 MCP 会清空本机笔记和写入回执。

### 4.3 可选：同时调试独立的 MCP 服务

04 调试的是 Agent 进程中的 MCP 客户端。要在真正的 `add_note` 或 `delete_note` 里停下，可在第二个编辑器窗口单独打开 **`mcp-server` 子目录**。在该窗口创建 `mcp-server/.vscode/launch.json`，内容如下。若已有配置，只将新对象追加到 `configurations` 数组。主窗口仍打开仓库根目录，使用原有的 01–04。

```json
{
  "version": "0.2.0",
  "configurations": [
    {
      "name": "MCP 笔记服务",
      "type": "debugpy",
      "request": "launch",
      "python": "${workspaceFolder}/.venv/Scripts/python.exe",
      "cwd": "${workspaceFolder}",
      "module": "mcp_server",
      "console": "integratedTerminal",
      "justMyCode": true
    }
  ]
}
```

先用该配置启动 8000，再启动 04。若已有普通 MCP 服务占用端口，先关闭它，重新启动后也需重启 04 以建立新连接。两个进程分别用自己的调试会话继续执行。

- [搜索笔记 server.py:212](../mcp-server/src/mcp_server/server.py#L212) 查看 `query`、`keyword`、`matched`。
- [新增笔记 server.py:154](../mcp-server/src/mcp_server/server.py#L154) 查看 `token.subject`、`title`、`body`。避免打印完整令牌。
- [删除决策 server.py:185](../mcp-server/src/mcp_server/server.py#L185) 查看 `note_id`、`decision`，确认拒绝时跳过删除。

## 5. 用 01 离线调试规划和工具依赖

完成[首次安装](../README.md)第 1 节后，选择 **01 离线调试 Agent 规划**，设好下表断点再按 `F5`。输入来自 [dependency 用例](../agent-server/evals/cases.py#L106)，没有网页请求，也不需要手动输入消息。

| 推荐断点 | 在 Debug Console 输入 | 预期观察 |
| --- | --- | --- |
| [middleware.py:71](../agent-server/agent/planning/middleware.py#L71) | `(plan.mode, [s.id for s in plan.steps])` | `('planned', ['s1', 's2'])` |
| [middleware.py:283](../agent-server/agent/planning/middleware.py#L283) | `(completed, ready.id if ready else None)` | 先选 `s1`，通过后选 `s2`，全部完成时为 `None` |
| [tools.py:182](../agent-server/agent/tools.py#L182) | `(tool.name, arguments, raw)` | 第一次 `lookup` 查 A 得 `LIME`，第二次 `transform` 反转得 `EMIL` |
| [middleware.py:214](../agent-server/agent/planning/middleware.py#L214) | `(step.result, verification.passed)` | 先是 `('LIME', True)`，再是 `('EMIL', True)` |

按 `F5` 继续到退出。Debug Console 中的报告应显示 `passed: 1`、`modelCalls: 8`、`toolCalls: 2`。8 次模拟调用包含 1 次规划、每步 2 次执行器调用和 1 次验证、最后 1 次汇总。评测用的 `lookup` 和 `transform` 只在 [fixtures](../agent-server/evals/harness.py#L39) 中注册。

## 6. 用 02 离线调试拒绝审批

选择 **02 离线调试拒绝审批**，设好下表断点，按 `F5`。测试会自动提交 [reject 用例](../agent-server/evals/cases.py#L221) 中的 `decision=False`，不需要打开页面点按钮。

| 断点 | 在 Debug Console 输入 | 预期观察 |
| --- | --- | --- |
| [evals/harness.py:142](../agent-server/evals/harness.py#L142) | `(result.stop_reason, len(calls))` | `('interrupt', 0)`，提出新增请求后暂停，尚未写入 |
| [evals/harness.py:146](../agent-server/evals/harness.py#L146) | `(pending.tool_call_id, case.decision)` | 记下本次调用 ID，决定为 `False` |
| [loop.py:307](../agent-server/agent/loop.py#L307) | `(decisions, interrupt_id)` | `decisions` 用上一步的调用 ID 映射到 `False`，`interrupt_id` 标识审批批次 |
| [evals/harness.py:150](../agent-server/evals/harness.py#L150) | `(result.text, len(calls))` | `('已拒绝', 0)`，没有调用写工具 |

Debug Console 中的报告应显示 `passed: 1`、`toolCalls: 0`。两个离线模式共用 [EvalAgent](../agent-server/evals/harness.py#L90)，保留执行图，用内存检查点和模拟工具替换外部依赖，跳过真实记忆入队。断点在 `server.py`、真实 MCP 或后台记忆任务时不会命中。

## 7. 其他入口与调试技巧

### 7.1 终端复现与 CLI

只想对照离线运行报告时，可以从根目录运行下面的命令。两条命令分别对应 01、02 的入口，直接在普通终端运行不会连接编辑器断点。

```powershell
Push-Location agent-server
uv run --locked python -m evals.run --case dependency
uv run --locked python -m evals.run --case reject
Pop-Location
```

想跟踪真实命令行聊天时，先准备第 4 节的数据库、Keycloak、MCP 和模型密钥，无需前端或 8010。CLI 会等待 MCP 授权，HTTP 的 `MCP_ENABLED=false` 开关对它无效。可从根目录用 Python 自带的 pdb 调试主线程。

```powershell
Set-Location agent-server
uv run --locked python -m pdb -c "break main.py:64" -c continue main.py "请用 calculator 计算 23*17"
```

停在 [main.py:64](../agent-server/main.py#L64) 后用 `p prompt` 查看问题，`n` 执行当前行，返回后用 `p result.text` 查看答案，`q` 退出。图节点可能运行在其他线程，追踪这些节点优先使用 01–04 的 debugpy。

### 7.2 单步、条件断点与超时

| 操作 | 默认快捷键 | 适合做什么 |
| --- | --- | --- |
| 切换断点 | `F9` | 临时关掉已经看懂的断点 |
| 启动或继续 | `F5` | 跑到下一个断点，跨异步任务时尤其有用 |
| 单步跳过 | `F10` | 执行当前行后查看刚赋值的变量 |
| 单步进入 / 跳出 | `F11` / `Shift+F11` | 进入函数内部或返回调用者 |
| 重启 / 停止 | `Ctrl+Shift+F5` / `Shift+F5` | 修改启动配置后重启，或结束当前调试进程 |

- 在 [tools.py:173](../agent-server/agent/tools.py#L173) 的红点上右键添加条件 `tool.name == "calculator"`，只观察计算器。在 [middleware.py:214](../agent-server/agent/planning/middleware.py#L214) 用 `not verification.passed` 只看验证失败。
- 切换 Call Stack（调用堆栈）中的线程和栈帧后，Variables、Watch 和 Debug Console 的可见变量也会变化。观察表达式只读取值，避免再次调用 `agent.chat()`、`handler()` 等会发起请求或写入的函数。
- 现有配置使用 `justMyCode: true`。需要进入 LangChain、LangGraph 等依赖源码时，可临时将所选配置的 `justMyCode` 改为 `false` 并重启调试。
- 网页运行默认限时 120 秒，停在断点上也会消耗时间。需要慢慢看时，可临时在 `agent-server/.env` 中设置 `AGENT_TIMEOUT_SECONDS=3600` 并重启 03 或 04，调试结束后恢复原值。该设置不改变单次模型网络超时、MCP 确认等待上限、离线评测或 CLI 的独立预算。

### 7.3 断点不生效时

| 现象 | 优先检查 |
| --- | --- |
| 只有蓝色 Run and Debug 按钮，看不到 01–04 | 打开的文件夹是否包含 [根目录 .vscode/launch.json](../.vscode/launch.json)？确认 Python Debugger 已启用，必要时按 `Ctrl+Shift+P` 执行 `Developer: Reload Window` |
| 启动提示找不到 Python 或模块 | 检查两套虚拟环境是否在对应子目录。启动入口应为 `agent.server` 或 `evals.run`，不要直接运行 `middleware.py` |
| 8010 端口冲突，或者网页有回复但 208 行没停 | 检查是否另开了手动启动的 Agent，核对 Network 中实际的 POST 地址、前端 `VITE_AGENT_URL` 和当前调试进程的端口 |
| 208 行能停，71 行不暂停 | 先看 `/health`、HTTP 状态和运行错误。检查规划开关。恢复已有任务可能直接复用计划，试试新建会话发一条新消息 |
| 命中 71 行但没有 214 行 | 检查 `plan.mode`。直接回答或工具失败都可能跳过验证，想看验证可运行 01 |
| 工具断点能停，但 MCP 服务文件不暂停 | 检查是否选了 04，`mcp.status` 是否为 `connected`，以及 8000 的独立进程是否也在调试，见第 4.3 节 |
| 停住后页面一直等待、再发请求返回 409 | 先按 `F5` 继续已有运行。当前 Agent 同时只允许执行一轮，断点暂停时可能仍占有运行锁 |
| 只看到部分回答或出现超时 | 查看本轮执行链路、`result.error` 或流中的 `RUN_ERROR`。故障排查可对照[错误协议](error-contract.md) |

结束调试后，用 `Shift+F5` 停止后端调试会话，前端和单独启动的 MCP 终端按 `Ctrl+C`。容器停止与下次启动见[启动指南第 9 节](../README.md)。

## 8. Logpoint 日志断点

### 8.1 第一次添加与查看输出

日志点适合回答「上一步输出了什么，下一步收到了什么」。命中时调试器计算你写的表达式，输出一行，程序继续执行。**只改启动配置不会自动创建日志点**，请在编辑器里按需添加。

1. 用仓库根目录的 [launch.json](../.vscode/launch.json) 选择 **01 离线调试 Agent 规划**。先在 Breakpoints 面板取消勾选其他普通断点，避免等在中途。
2. 打开 [agent-server/agent/tools.py:182](../agent-server/agent/tools.py#L182)，找到 `return ToolResult.parse(raw, ...)`。如果该行有红点，先移除它。**右键行号左侧空白处 → Add Logpoint…（添加日志点）**。
3. 把下面这一整行粘贴到日志消息框，按回车。行号旁应出现菱形。花括号内是 Python 表达式，外面是固定文字，无需再套 `print()`。

```text
[工具] {tool.name} 输入={arguments} 输出={raw}
```

4. 按 `F5`，用 `Ctrl+Shift+Y` 打开 **Debug Console**。只设这一处就会先后看到 `lookup` 与 `transform` 两行。想看前后关系，再加第 8.2 节其余四处。
5. 要修改模板，右键菱形选择编辑断点。要临时关闭，在 Breakpoints 面板取消勾选对应项。若要停下检查对象，另选一行放普通断点。操作参考 [VS Code 日志点说明](https://code.visualstudio.com/docs/debugtest/debugging#_logpoints)。

**输出去哪看？** 当前仓库对短时评测和持续运行的服务采用不同设置。

| 启动方式 | 程序本身的输出 | 日志点输出 |
| --- | --- | --- |
| 01、02 按 F5 | Debug Console 自动打开，显示 [run.py 打印的 JSON 报告](../agent-server/evals/run.py#L66) | 同一面板，可对照执行步骤与最终评分 |
| 03、04 按 F5 | Terminal 保留服务启动、登录提示、HTTP 访问日志 | Debug Console 单独看选中的步骤 |
| 在 PowerShell 直接执行 `uv run` | 当前终端 | 未连接调试器时不会触发编辑器日志点 |

01、02 使用 `"console": "internalConsole"`。03、04 保留 `"console": "integratedTerminal"`，如需把程序输出也复制到 Debug Console，可仅在对应配置中增加 `"redirectOutput": true` 并重启调试。详情见 [Python 调试输出选项](https://code.visualstudio.com/docs/python/debugging#_redirectoutput)。若使用之前单独创建的 `.code-workspace`，请确认选中的是根目录下的配置，同名的工作区配置可能仍使用旧设置。

### 8.2 用 01 看两个步骤怎样衔接

下表每一行对应一个日志点，只复制最后一列里的内容。日志点在目标语句执行前读取变量。例如第 70 行还没拿到 `plan`，第 78 行已经有完整的 `plan` 和 `task`。

| 阶段 | 在哪一行右键 | 粘贴到 Log Message 的内容 |
| --- | --- | --- |
| 规划完成 | [middleware.py:78](../agent-server/agent/planning/middleware.py#L78) | `[计划] 模式={plan.mode} 步骤={[s.id for s in plan.steps]}` |
| 选择步骤 | [middleware.py:283](../agent-server/agent/planning/middleware.py#L283) | `[调度] 已完成={sorted(completed)} 下一步={ready.id if ready else None}` |
| 工具返回 | [tools.py:182](../agent-server/agent/tools.py#L182) | `[工具] {tool.name} 输入={arguments} 输出={raw}` |
| 验证完成 | [middleware.py:214](../agent-server/agent/planning/middleware.py#L214) | `[验证] 步骤={step.id} 结果={step.result} 通过={verification.passed}` |
| 用例返回 | [harness.py:150](../agent-server/evals/harness.py#L150) | `[结果] 原因={result.stop_reason} 回答={result.text} 工具次数={len(calls)}` |

本仓库 `dependency` 离线用例的实测输出如下，末尾的 JSON 评测报告已省略。

```text
[计划] 模式=planned 步骤=['s1', 's2']
[调度] 已完成=[] 下一步=s1
[工具] lookup 输入={'key': 'A'} 输出=LIME
[验证] 步骤=s1 结果=LIME 通过=True
[调度] 已完成=['s1'] 下一步=s2
[工具] transform 输入={'value': 'LIME'} 输出=EMIL
[验证] 步骤=s2 结果=EMIL 通过=True
[调度] 已完成=['s1', 's2'] 下一步=None
[结果] 原因=completed 回答=EMIL 工具次数=2
```

读日志时先核对 **第一步的输出 `LIME` 是否成为第二步的输入**。如果查值正确但转换参数错误，回到第 2.2 节查看步骤上下文和模型生成的参数。若参数正确而输出错误，再进入工具函数。末尾的 `下一步=None` 在这里表示步骤都已完成，接下来进入汇总。

### 8.3 用 02 验证拒绝审批后没有执行写入

| 阶段 | 在哪一行右键 | 粘贴到 Log Message 的内容 |
| --- | --- | --- |
| 第一次返回 | [harness.py:142](../agent-server/evals/harness.py#L142) | `[首次] 原因={result.stop_reason} 工具次数={len(calls)}` |
| 模拟点击拒绝 | [harness.py:145](../agent-server/evals/harness.py#L145) | `[决定] 调用={pending.tool_call_id} 同意={case.decision}` |
| 恢复检查点 | [loop.py:307](../agent-server/agent/loop.py#L307) | `[恢复] 批次={interrupt_id} 决定={decisions}` |
| 第二次返回 | [harness.py:150](../agent-server/evals/harness.py#L150) | `[结果] 原因={result.stop_reason} 回答={result.text} 工具次数={len(calls)}` |
| 最终判分 | [harness.py:179](../agent-server/evals/harness.py#L179) | `[评测] 用例={case.name} 错误={error or '无'} 检查={checks}` |

预期第一次返回 `interrupt`，恢复时 `decisions` 里同一个调用 ID 对应 `False`，第二次回答为「已拒绝」。两次工具次数都应为 0。最后核对 `checks` 中的 `approval`、`tools` 和 `answer`。同一行已有相同模板时直接复用。

### 8.4 从网页跟踪一次运行

**切到 03 或 04 前，先禁用离线示例中打印正文、参数和原始结果的日志点。** 日志点跟随源码位置，切换配置后仍可能生效。网页模板默认打印 ID、数量、字段名与状态，避免输出密钥、登录链接、完整提示词、用户笔记或记忆原文。表达式只读取数据，避免调用模型、工具或数据库。

第一次只加 `[请求]`、`[计划]`、`[模型输出]`、`[工具返回]`、`[完成]` 五个点，再发送「请调用 calculator 计算 23*17」。预期能看到模型请求 `calculator`、工具返回 `391.0`、本轮正常结束。其余按问题选择，避免每次停下来或输出过多。

**A. 请求进入后端。** 在浏览器 Network 找到 `POST /agent`，用请求体的 `runId` 对照下表。若浏览器里没有 POST，从第 2.1 节前端的 `send` 和 `runFetch` 查起。

| 阶段 | 在哪一行右键 | 粘贴到 Log Message 的内容 |
| --- | --- | --- |
| 收到请求 | [server.py:208](../agent-server/agent/server.py#L208) | `[请求] 会话={run_input.thread_id} run={run_input.run_id} 消息数={len(run_input.messages)}` |
| 识别操作 | [server.py:238](../agent-server/agent/server.py#L238) | `[意图] run={run_input.run_id} 续写来源={resume_of} 审批数={len(approvals)}` |
| 认领成功 | [runs.py:43](../agent-server/agent/application/runs.py#L43) | `[认领] run={run_id} 已存消息数={len(persisted['messages'])}` |
| 读取检查点 | [loop.py:278](../agent-server/agent/loop.py#L278) | `[检查点] 会话={thread_id} 旧消息数={len(stored)} 待执行={snapshot.next} 中断数={len(snapshot.interrupts)}` |
| 图输入 | [loop.py:330](../agent-server/agent/loop.py#L330) | `[图输入] 类型={type(graph_input).__name__} 恢复取消={resume_cancelled}` |

**B. 计划与模型输入。** 重点比较步骤允许的工具和模型实际收到的工具。模型调用前如果没有预期工具，先看注册与步骤白名单。

| 阶段 | 在哪一行右键 | 粘贴到 Log Message 的内容 |
| --- | --- | --- |
| 规划输入 | [middleware.py:70](../agent-server/agent/planning/middleware.py#L70) | `[规划输入] 问题长度={len(str(user.content))} 历史长度={len(history[-12000:])}` |
| 规划或验证响应 | [service.py:43](../agent-server/agent/planning/service.py#L43) | `[结构化] 角色={purpose} JSON长度={len(content)}` |
| 计划与依赖 | [middleware.py:78](../agent-server/agent/planning/middleware.py#L78) | `[计划] 模式={plan.mode} 依赖={[(s.id,s.depends_on) for s in plan.steps]}` |
| 选择步骤 | [middleware.py:283](../agent-server/agent/planning/middleware.py#L283) | `[调度] 已完成={sorted(completed)} 下一步={ready.id if ready else None}` |
| 步骤工具 | [middleware.py:164](../agent-server/agent/planning/middleware.py#L164) | `[执行] 步骤={step.id} 第{step.calls}次 允许工具={[t.name for t in allowed]}` |
| 短期压缩 | [short_term.py:75](../agent-server/agent/memory/short_term.py#L75) | `[摘要] 当前消息数={len(state['messages'])} 需要更新={update is not None}` |
| 记忆候选 | [context_builder.py:58](../agent-server/agent/memory/context_builder.py#L58) | `[检索] 缓存命中={metrics['cacheHit']} 候选数={metrics['candidates']}` |
| 记忆注入 | [context_builder.py:105](../agent-server/agent/memory/context_builder.py#L105) | `[记忆] 摘要长度={len(summary)} 剩余预算={remaining} 注入长度={len(memories)}` |
| 主模型输入 | [graph.py:153](../agent-server/agent/graph.py#L153) | `[模型输入] 消息数={len(request.messages)} 工具={[t.name for t in request.tools]} 估算输入={size} 剩余={remaining}` |

**C. 模型、工具、验证与回答。** `[模型输出]` 中的请求工具列表非空时，表示模型提出了调用请求。`[工具输入]` 表示进入工具分发，`[工具返回]` 表示处理函数已经返回。要确认业务是否成功，再检查 `[工具消息]` 和 `[验证]`。

| 阶段 | 在哪一行右键 | 粘贴到 Log Message 的内容 |
| --- | --- | --- |
| 主模型输出 | [graph.py:186](../agent-server/agent/graph.py#L186) | `[模型输出] 文本长度={len(str(message.content))} 请求工具={[c['name'] for c in getattr(message,'tool_calls',[])]}` |
| 工具执行前 | [tools.py:173](../agent-server/agent/tools.py#L173) | `[工具输入] 名称={tool.name} 参数名={sorted(arguments)} 只读={tool.read_only}` |
| 工具返回后 | [tools.py:182](../agent-server/agent/tools.py#L182) | `[工具返回] 名称={tool.name} 返回类型={type(raw).__name__} 计算结果={raw if tool.name == 'calculator' else '省略'}` |
| 网页工具消息 | [graph.py:286](../agent-server/agent/graph.py#L286) | `[工具消息] 调用={message.tool_call_id} 状态={message.status}` |
| 验证输入 | [middleware.py:209](../agent-server/agent/planning/middleware.py#L209) | `[证据] 步骤={step.id} 工具结果数={len(tools)} 结果长度={len(step.result)}` |
| 验证输出 | [middleware.py:214](../agent-server/agent/planning/middleware.py#L214) | `[验证] 步骤={step.id} 通过={verification.passed} 已重规划={task.replans}` |
| 重规划返回 | [middleware.py:232](../agent-server/agent/planning/middleware.py#L232) | `[重规划] 旧版本={task.version} 保留数={len(completed)} 新步骤数={len(plan.steps)}` |
| 推进任务 | [middleware.py:248](../agent-server/agent/planning/middleware.py#L248) | `[推进] 版本={task.version} 阶段={task.phase} 当前步骤={task.current_step_id}` |
| 汇总前 | [middleware.py:134](../agent-server/agent/planning/middleware.py#L134) | `[汇总] 成功步骤={[s.id for s in task.steps if s.status == 'succeeded']}` |
| 回答生成 | [loop.py:420](../agent-server/agent/loop.py#L420) | `[回答] run={context.run_id} 字符数={len(text)} 已流式输出={context.streamed_text}` |

`direct` 可以正常调用工具，但不会打印步骤调度、逐步验证和汇总日志。`planned` 在执行与汇总时会跳过短期压缩。只在分支实际经过时才会产生日志。

**D. 回显、持久化与后台处理。** 历史提交和 SSE 在生成过程中会多次出现。输出过多时先关闭 SSE 行，仅保留批次和链路统计。

| 阶段 | 在哪一行右键 | 粘贴到 Log Message 的内容 |
| --- | --- | --- |
| 历史已提交 | [history.py:350](../agent-server/agent/history.py#L350) | `[历史] run={self.run_id} 序号={sequences} 事件={[r['type'] for r in rows]}` |
| SSE发送前 | [server.py:414](../agent-server/agent/server.py#L414) | `[SSE] run={run_input.run_id} 序号={sequence} 事件={event.type}` |
| 记忆任务入队 | [loop.py:614](../agent-server/agent/loop.py#L614) | `[入队] run={context.run_id} 输入长度={len(user_text)} 输出长度={len(assistant_text)}` |
| 本轮返回 | [server.py:309](../agent-server/agent/server.py#L309) | `[完成] run={claim.run_id} 原因={result.stop_reason} 错误={result.error.code.value if result.error else None} 用量={result.usage}` |
| 链路保存前 | [server.py:284](../agent-server/agent/server.py#L284) | `[链路] run={claim.run_id} trace={trace.id} 事件数={recorder.events} 批次={recorder.commits}` |
| 后台提取 | [jobs.py:158](../agent-server/agent/memory/jobs.py#L158) | `[提取] run={job['run_id']} 候选数={len(candidates)}` |
| 后台审核 | [jobs.py:163](../agent-server/agent/memory/jobs.py#L163) | `[审核] run={job['run_id']} 通过={review.allowed} 评分={review.score}` |

`[完成]` 记录一次调用返回，仍需看原因是 `completed`、`interrupt` 还是超限。后台记忆任务可能稍后才执行，用 `run` 对齐。若历史和 SSE 都有文本事件，网页却没有文字，在浏览器检查 [applyEvent](../front/src/hooks/useAgentChat.ts#L62) 的 `event.type` 和 `generationId`。浏览器与 Python 调试器分别管理各自的断点。

### 8.5 专项日志点

**04 的笔记与确认。** 前七行加在 Agent 进程，最后三行加在第 4.3 节单独启动的 MCP 调试会话。两个项目都有 `server.py`，请按链接打开正确文件。

| 阶段 | 在哪一行右键 | 粘贴到 Log Message 的内容 |
| --- | --- | --- |
| 登录后挂载 | [loop.py:165](../agent-server/agent/loop.py#L165) | `[挂载] 工具={[t.name for t in mcp_tools]}` |
| 等待新增审批 | [server.py:317](../agent-server/agent/server.py#L317) | `[待审批] run={claim.run_id} 批次={approval.interrupt_id} 数量={len(approval.actions)}` |
| 新增审批回复 | [loop.py:307](../agent-server/agent/loop.py#L307) | `[恢复] 批次={interrupt_id} 决定={decisions}` |
| 远端调用前 | [mcp_client.py:209](../agent-server/agent/mcp_client.py#L209) | `[MCP请求] 工具={name} 参数名={sorted(arguments)} 只读={read_only}` |
| 远端返回 | [mcp_client.py:214](../agent-server/agent/mcp_client.py#L214) | `[MCP返回] 工具={name} 协议错误={result.is_error}` |
| 删除确认请求 | [mcp_client.py:400](../agent-server/agent/mcp_client.py#L400) | `[删除确认] id={elicit_id}` |
| 删除确认回复 | [server.py:195](../agent-server/agent/server.py#L195) | `[确认回复] id={body.id} 决定={body.action}` |
| 笔记服务搜索 | [server.py:212](../mcp-server/src/mcp_server/server.py#L212) | `[搜索] 查询长度={len(query)} 命中数={len(matched)}` |
| 笔记服务新增前 | [server.py:154](../mcp-server/src/mcp_server/server.py#L154) | `[新增] 标题长度={len(title)} 正文长度={len(body)}` |
| 笔记服务删除前 | [server.py:185](../mcp-server/src/mcp_server/server.py#L185) | `[删除] 笔记={note_id} 决定={type(decision).__name__}` |

新增拒绝后不应出现该次 `add_note` 的远端调用。删除确认按 `id` 对照请求与回复。协议成功也可能带回用户拒绝或业务失败，在 [tools.py:210](../agent-server/agent/tools.py#L210) 用 `[写入] 工具={tool.name} 状态={result.status} 错误={result.error.code.value if result.error else None}` 查看最终写入状态。

**取消、恢复、报错和预算。** 想排查之前遇到的 `LIMIT_EXCEEDED`，优先加 `[超限]`。若只有汇总错误码，先从第 5、6 节查看用例的 `result`，或从第 1 节的网页返回位置查看 `result.error.limit`（有错误时）。

| 阶段 | 在哪一行右键 | 粘贴到 Log Message 的内容 |
| --- | --- | --- |
| 取消请求 | [server.py:178](../agent-server/agent/server.py#L178) | `[取消] run={body.runId} 状态={detail['status']} 仍活动={active is not None}` |
| 续写检查 | [loop.py:357](../agent-server/agent/loop.py#L357) | `[续写] 消息={partial.message_id} 前缀长度={len(partial.text)} 已有完整候选={saved is not None}` |
| 断线补发 | [server.py:450](../agent-server/agent/server.py#L450) | `[补发] run={run_id} 游标={after}` |
| 运行超限 | [loop.py:639](../agent-server/agent/loop.py#L639) | `[超限] 原因={reason} 已用秒={round(tracker.elapsed,1)} 上限秒={tracker.limits.timeout} 模型次数={tracker.iterations}` |
| 准备重试 | [retry.py:259](../agent-server/agent/runtime/retry.py#L259) | `[重试] 操作={label} 下一次={number+1} 等待秒={round(delay,2)} 异常={type(exc).__name__}` |
| 任务失败 | [middleware.py:300](../agent-server/agent/planning/middleware.py#L300) | `[失败] 步骤={task.current_step_id} 阶段={task.phase} 版本={task.version}` |
| 网页运行异常 | [server.py:357](../agent-server/agent/server.py#L357) | `[异常] run={run_input.run_id} 错误={error.code.value} 限制={error.limit} 已有输出={partial_output}` |

### 8.6 如何从日志定位问题

| 看到的现象 | 接下来怎么查 |
| --- | --- |
| 只有最终 JSON，没有步骤 | 确认在行号旁看得到菱形、已勾选，使用 F5 启动，并打开对应调试会话的 Debug Console。先用 01 的 `tools.py:182` 验证 |
| 显示变量未定义 | 看变量是否在当前函数内、赋值语句是否已经执行。把日志点放到赋值后的下一条可执行语句 |
| 同一句连续出现两次 | 多行函数调用可能多次回到同一源码行。先核对步骤、调用 ID 和最终 `toolCalls`，不要只靠日志行数判断重复执行 |
| JSON 报告之后还有步骤日志 | 调试器可能延后显示部分日志。用步骤 ID、运行 ID 或事件序号核对执行顺序。需要纯 JSON 时，在 `agent-server` 目录运行 `uv run --locked python -m evals.run --case dependency --output eval-report.json` |
| 有模型工具请求，没有工具返回 | 先查审批、工具范围和运行预算。若已进入 `[工具输入]` 再看工具异常、远端状态或超时 |
| 执行太久后出现 `LIMIT_EXCEEDED` | `原因=timeout` 才能确认超时。01、02 的 [EvalAgent](../agent-server/evals/harness.py#L92) 单独设为 120 秒。取消勾选普通断点，保留日志点重跑一次，避免手动暂停占用预算 |
| 步骤信息太多 | 先按 `runId` 和步骤 ID 找到第一个异常阶段，再关闭无关日志点，给异常位置加普通断点查看完整对象 |
