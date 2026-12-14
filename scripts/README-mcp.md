# ARD MCP 服务

把调试器构建的异步逻辑执行链以 [MCP](https://modelcontextprotocol.io) 工具的形式暴露给 AI 客户端。

数据源与调试面板、`Export JSON` 按钮完全一致，不额外采集。

## 为什么不做 `@ardb` 聊天参与者

VS Code 1.100 之后，`Chat Participant API` 已被标记废弃：

> Chat participants are deprecated and are not supported in the Copilot harness.
> Do not use it for new Copilot integrations.

官方给出的替代方案是 **agent plugin（skills + MCP server）**。因此这里直接走 MCP。

## 启动方式

MCP 服务是一个通过 stdin/stdout 通信的进程，由客户端负责拉起。手动测试：

```bash
python3 scripts/ardb_mcp_server.py --workspace /path/to/async-os
```

`--workspace` 指向包含 `temp/` 目录的工作区（`temp/ardb_snapshot.json` 与 `temp/ardb_session.json` 就在那里）。

## 提供的工具

| 工具 | 参数 | 返回 |
|---|---|---|
| `get_snapshot` | 无 | 当前停止点的完整链路树、进程与核信息、已结束协程列表 |
| `list_tasks` | 无 | 最近一次导出会话中的所有协程（表格） |
| `explain_node` | `{ "cid": 15 }` | 指定协程的详情 |

## 客户端配置

### VS Code

在工作区建 `.vscode/mcp.json`：

```json
{
  "servers": {
    "ardb": {
      "type": "stdio",
      "command": "python3",
      "args": [
        "${workspaceFolder}/scripts/ardb_mcp_server.py",
        "--workspace",
        "${workspaceFolder}"
      ]
    }
  }
}
```

也可以放到用户级 `settings.json` 的 `mcp.servers` 下，对所有项目生效。

### Claude Desktop

编辑 `claude_desktop_config.json`：

```json
{
  "mcpServers": {
    "ardb": {
      "command": "python3",
      "args": [
        "/home/doris/async-debug-main/scripts/ardb_mcp_server.py",
        "--workspace",
        "/home/doris/async-os"
      ]
    }
  }
}
```

### 其他客户端

凡是支持 stdio 传输的 MCP 客户端，都按上面同样的 `command` + `args` 填写即可。

## 使用流程

1. 启动 async-os 调试，程序在某个断点停下来
2. 在 AI 对话框里问：「当前这条异步调用链是什么？」
3. AI 调用 `get_snapshot`，拿到链路后作答

如果需要历史会话（多个快照），先在调试面板点一次 `Export JSON`，`list_tasks` 才有数据。

## 数据格式说明

`get_snapshot` 返回的文本里：

- `ASYNC` 是协程，经过 `poll` 断点记录在影子栈里
- `SYNC` 是当前协程正在执行的普通函数调用
- `KERN` / `USER` 表示所在特权级
- `CID` 是分配序号，**不连续是正常的**（两次停止之间生灭的协程会占号但不出现在快照里）

## 验证

```bash
python3 test/test_mcp_protocol.py
```

这个脚本按 MCP 协议直接喂 JSON-RPC 消息，检查 `initialize`、`tools/list`、三个工具调用和未知方法的错误处理。
