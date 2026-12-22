# mcp-server

用官方 Python SDK（`mcp.server.mcpserver.MCPServer`）写的学习笔记服务。Streamable HTTP 传输，默认 `http://127.0.0.1:8000/mcp`。

| 原语 | 名字 | 作用 |
|---|---|---|
| Tool | `add_note` / `delete_note` / `search_notes` | 记笔记、删除、搜索。删除和新增需要写权限 |
| Resource | `notes://catalog` | 笔记目录 |
| Resource 模板 | `notes://{note_id}` | 读一条笔记，例如 `notes://n1` |
| Prompt | `summarize_notes` | 总结笔记库的提示词 |
| Prompt | `quiz_from_notes` | 按主题出题的提示词 |

登录由 Keycloak 签发 access token，这个进程只校验 token。笔记按用户名分开，存在进程内存里；服务退出后，每个人恢复成三条种子笔记。alice 可以新增和删除，bob 只有读取权限。

先按[首次启动指南](../README.md)第 4 节启动 Keycloak，确认 study realm 已导入。另开终端，从仓库根目录运行以下命令。

```powershell
Set-Location mcp-server
uv sync --locked
uv run --locked python -m mcp_server
```

单独运行后停在 HTTP 上等待客户端。`agent-server` 不会拉起这个进程，要先在这里启动，再去跑 agent。

监听地址由 `MCP_HOST` 和 `MCP_PORT` 控制，默认 `127.0.0.1:8000`。修改地址时需核对本服务的 `MCP_RESOURCE_URL`、Agent 的 `MCP_URL` 和 [Keycloak audience](../keycloak/study-realm.json#L93)，三者默认均为 `http://127.0.0.1:8000/mcp`。

登录由 Agent 发起。验证时打开 [Agent 的 MCP 状态](http://127.0.0.1:8010/agent/mcp/status)，检查 `status=connected` 和 `username`。新增审批、删除确认与写入回执的实现见[源码导读](../docs/agent-code-walkthrough.md)第 5 节。
