# Nexus Agent 首次启动指南

Nexus Agent 用 LangGraph 编排模型、工具和人工确认，支持网页和命令行。第一次读代码，建议先跑两个离线用例，再启动网页。

[跟着一次请求读源码](docs/agent-code-walkthrough.md) · [技术架构与目录](项目架构与目录说明.md) · [规划与验证](docs/planner-workflow.md) · [后端配置与测试](agent-server/README.md) · [笔记服务](mcp-server/README.md)

想从网页发消息并在 Python 中逐步调试，请看[断点调试手册](docs/agent-debugging.md)。用 03 调试网页聊天，用 04 追踪笔记工具，01 和 02 可以离线练习。

| 想做什么 | 按顺序执行 | 成功标志 |
| --- | --- | --- |
| 看规划、工具、拒绝审批怎么跑 | 第 1、2 节 | 离线报告 `passed: 2`，无需密钥、Docker 或前端 |
| 用网页聊天、调用本地工具 | 第 1、3、5、6 节，选「仅聊天」 | `agent.status=ready`，能实际收到回答 |
| 用网页读写学习笔记 | 第 1、3、4、5、6 节，选「完整功能」 | 还需 `mcp.status=connected`，能读笔记目录 |
| 用命令行聊天 | 第 1、3、4、7 节，跳过前端安装 | 终端输出回答与用量 |

## 1. 拉代码并安装 Agent 依赖

以下示例使用 Windows PowerShell。准备 Git 和 [uv](https://docs.astral.sh/uv/)，Python 推荐与 [CI](.github/workflows/ci.yml) 一致的 3.12。按情况选择下面一组命令。

**新克隆**，在准备存放项目的目录执行。

```powershell
git clone https://github.com/zhoulei06/AI-Study.git
Set-Location AI-Study
uv --version
uv python install 3.12
Push-Location agent-server
uv sync --locked --python 3.12
Pop-Location
```

**已有仓库**，进入含 `agent-server` 和 `front` 的根目录执行。已有可用虚拟环境时，指定另一版本的 `--python` 可能让 uv 重建环境，以下命令沿用兼容的解释器。

```powershell
Push-Location agent-server
uv sync --locked
Pop-Location
```

两个 Python 子项目各自使用独立的 `.venv` 和 `uv.lock`。第一次同步会下载依赖，包括本地向量模型所需的 Python 包。

**后续每个命令块都从仓库根目录开始**，长时间运行的命令各开一个终端。下文使用 `docker compose -f` 指定文件，避免混淆两个 Compose 项目。离线评测无需占用下列端口。

| 本机端口 | 对应服务 | 何时需要 |
| --- | --- | --- |
| 5432 | PostgreSQL + pgvector | 真实聊天 |
| 8010、5173 | FastAPI、Vite | 网页 |
| 8080、8000、3030 | Keycloak、MCP、OAuth 回调 | 笔记功能及 CLI |

## 2. 先跑一次离线验证

```powershell
Push-Location agent-server
uv run --locked python -m evals.run --case dependency --case reject
Pop-Location
```

看 JSON 顶层的 `mode: "offline"`、`total: 2`、`passed: 2`。第一例先查值再反转字符串，第二例拒绝新增笔记，`toolCalls` 应为 0。执行图使用预设模型、模拟工具和内存检查点，安装依赖后即可运行。可对照[源码导读中的断点](docs/agent-code-walkthrough.md)观察状态变化。

## 3. 准备真实聊天环境

启动 Docker Desktop 或可用的 Docker 引擎，确认支持 Compose v2。网页还需要 Node.js 22 和 pnpm 10（CI 使用 10.9.0）。命令行用户跳过第二个代码块。

```powershell
docker info --format '{{.ServerVersion}}'
docker compose version
docker compose -f agent-server/docker-compose.yml up -d
docker compose -f agent-server/docker-compose.yml exec -T postgres pg_isready -U study -d study
```

等到显示 `accepting connections` 再启动 Agent。若容器还在初始化，稍后重跑最后一行。默认数据库为 `postgresql://study:study@127.0.0.1:5432/study`，镜像已含 pgvector，应用启动时会建表和迁移。

```powershell
node --version
pnpm --version
Push-Location front
pnpm install --frozen-lockfile
Pop-Location
```

复制[环境变量模板](agent-server/.env.example)，已有配置会保留。

```powershell
if (-not (Test-Path .\agent-server\.env)) {
    Copy-Item .\agent-server\.env.example .\agent-server\.env
}
```

用编辑器打开 `agent-server/.env`，把 [DeepSeek API Key](https://platform.deepseek.com/api_keys) 填在 `DEEPSEEK_API_KEY=` 后面。默认模型为 `deepseek-chat`，地址为 `https://api.deepseek.com`。密钥只放在后端本机配置中。真实问答、规划和后台记忆提取可能产生 API 费用。

首次初始化还会从 Hugging Face 加载 `BAAI/bge-small-zh-v1.5`，在 CPU 上生成记忆向量。即使关闭 MCP 也需要数据库和向量模型。**只想体验网页聊天可直接跳到第 5 节。**

## 4. 启用学习笔记

先在根目录启动 Keycloak，等待 `study` realm 导入成功。

```powershell
docker compose -f keycloak/docker-compose.yml up -d
(Invoke-RestMethod 'http://localhost:8080/realms/study/.well-known/openid-configuration').issuer
```

初次拉镜像和导入可能较慢。若第二行暂时失败，稍后重试，预期返回 `http://localhost:8080/realms/study`。可用 `docker compose -f keycloak/docker-compose.yml logs --tail 50` 查看进度。

**终端 A** 启动 MCP 服务并保持运行。首次安装或依赖变化时才需要同步。

```powershell
Set-Location mcp-server
uv sync --locked
uv run --locked python -m mcp_server
```

确认日志出现 `study-notes MCP server: http://127.0.0.1:8000/mcp`，且 HTTP 服务已开始监听。MCP 是供 Agent 调用的协议端点，登录从下一步的 Agent 发起。

| 本机演示账号 | 密码 | 用途 |
| --- | --- | --- |
| alice | alice | 读取、新增、删除自己的笔记，首次体验推荐 |
| bob | bob | 只读自己的笔记 |
| admin | admin | Keycloak 管理台，管理时选择 study realm |

## 5. 启动网页后端

**终端 B** 只执行下面一组。开关仅影响当前终端启动的 HTTP 服务。

**仅聊天**，跳过 Keycloak 和 MCP。

```powershell
Set-Location agent-server
$env:MCP_ENABLED = "false"
uv run --locked python -m agent.server
```

**完整功能**，先完成第 4 节。

```powershell
Set-Location agent-server
$env:MCP_ENABLED = "true"
uv run --locked python -m agent.server
```

浏览器弹出登录页时用 `alice / alice`。没有自动弹出时，打开终端打印的完整授权链接，约 5 分钟内完成。Keycloak 使用 `localhost:8080`，回调地址为 `http://127.0.0.1:3030/callback`，需留出 3030 端口。已有浏览器登录会话时可能直接完成授权。

**在另一个终端检查就绪状态**，初始化期间可重复执行。

```powershell
Invoke-RestMethod 'http://127.0.0.1:8010/health' | ConvertTo-Json -Depth 6
```

| 返回字段 | 含义 |
| --- | --- |
| 顶层 `status=ok` | HTTP 服务已响应，会话历史可用 |
| `agent.status=initializing → ready` | 模型和执行图初始化完成后可以提问。密钥和上游服务是否可用还需实际问一次 |
| `mcp.status=disabled` | 当前选择了仅聊天 |
| `mcp.status=connecting → connected` | 授权后工具已挂载，核对 `mcp.username` |
| 任一子状态为 `unavailable` | 查看对应的 `error`、`errorInfo` 和终端日志，见第 8 节 |

[服务启动代码](agent-server/agent/server.py) 先打开历史库，再并行初始化 Agent 和连接 MCP。登录完成后还要等 Agent 就绪才能挂载笔记工具。仅 MCP 失败时，已就绪的本地工具仍可用。

## 6. 打开网页并验收

**终端 C** 启动前端。

```powershell
Set-Location front
pnpm dev
```

打开 [Nexus Agent](http://127.0.0.1:5173)，新建会话。建议逐项检查。

1. 发送「请调用 calculator 计算 23*17」。预期结果为 **391**。展开工具记录看参数和结果，在「执行链路」查看本轮实际调用。
2. 刷新页面，确认同一会话仍有刚才的问答。这一步验证历史读取。
3. 完整功能下发送「请读取 notes://catalog，列出笔记标题」。新启动的笔记服务有 Tool、Resource、Prompt 三条种子笔记。
4. 可选验证写入审批。用 alice 发送「请新增笔记，标题为启动测试，正文为 hello」。先选择拒绝，再查目录确认没有新增。若想实际保存，重新发送并同意。

Keycloak 管理笔记访问。当前同一部署的浏览器共享聊天历史，默认 owner 为 `local`。MCP 笔记保存在进程内存，重启 MCP 会重置。聊天历史、检查点及长期记忆保存在 PostgreSQL。演示账号与本机配置仅供开发使用。

## 7. 可选的命令行入口

完成第 1、3、4 节后，从根目录运行。CLI 直接创建 Agent，会等待 MCP 授权，不读取 HTTP 入口的 `MCP_ENABLED` 开关。无需启动 8010 和前端，避免与另一实例同时占用登录回调端口。

```powershell
Set-Location agent-server
uv run --locked python main.py "请调用 calculator 计算 23*17"
```

多轮聊天时在根目录执行 `Set-Location agent-server` 后运行 `uv run --locked python main.py`，输入 `quit` 退出。预算参数见 [Agent README](agent-server/README.md)。

## 8. 常见问题

| 现象 | 排查顺序 |
| --- | --- |
| 8010 连不上或启动即退出 | 检查 Docker 引擎、5432 端口和第 3 节的 `pg_isready`。若改用其他数据库，核对 `MEMORY_DATABASE_URL` 和 pgvector |
| 历史能打开，发消息返回 503 | 查 `agent.status`。初始化中先等待，失败时核对后端密钥、向量模型下载和日志。修正后重启 Agent |
| Hugging Face 下载失败 | 检查网络、代理和证书。仅当模型已完整缓存，才可在启动 Agent 的终端设置 `$env:HF_HUB_OFFLINE = "1"` |
| 登录卡住或没有笔记工具 | 查看 `/agent/mcp/status`，核对开关、realm、8000 监听、3030 占用及登录用户。MCP 连接重试耗尽后，恢复依赖并重启 Agent |
| 页面无法请求后端 | 检查 Vite 是否改用了 5174 等端口。默认 CORS 放行 5173。后端改 `AGENT_PORT` 时，在前端启动前把 `VITE_AGENT_URL` 改为包含 `/agent` 的完整地址 |
| 返回 409 | 当前服务同时只执行一轮，等待或取消已有运行。若是审批冲突，刷新会话确认仍在等待，不要重复提交旧请求 |
| 想改 MCP 地址 | 同步调整 MCP 的 `MCP_HOST`、`MCP_PORT`、`MCP_RESOURCE_URL`，Agent 的 `MCP_URL`，以及 [realm 配置](keycloak/study-realm.json)中的 audience。修改文件后需重新导入 realm |

## 9. 停止与再次启动

在前端、Agent、MCP 终端依次按 `Ctrl+C`，再按需停止容器。仅聊天可跳过 Keycloak 命令。

```powershell
docker compose -f keycloak/docker-compose.yml stop
docker compose -f agent-server/docker-compose.yml stop
```

下次从第 3 节的数据库启动命令开始，按所选模式继续，依赖未变可跳过安装。PostgreSQL 沿用 `agent-demo` 项目的数据卷，保留数据时不要执行 `down -v`。若确实要重导本机演示 realm，先确认可以丢弃容器内手动修改，再仅对 `keycloak/docker-compose.yml` 执行 `down` 和 `up -d`。
