#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
[ardb-mcp] ARD 调试器 MCP 服务。

把调试器构建的异步逻辑执行链以 MCP 工具的形式暴露给 AI 客户端
（VS Code Copilot、Claude Desktop、Cursor 等）。

数据源与面板、导出接口完全一致，不额外采集：
  temp/ardb_snapshot.json   当前停止点的快照
  temp/ardb_session.json    导出过的会话

用法：
  python3 ardb_mcp_server.py --workspace /path/to/async-os

然后在 AI 客户端配置里以 stdio 方式启动即可。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any


# ── JSON-RPC 基础 ────────────────────────────────────────────────

PROTOCOL_VERSION = "2024-11-05"


def _send(obj: dict) -> None:
    """把一条 JSON-RPC 消息写到 stdout。MCP 用行分隔的 JSON。"""
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _error(req_id: Any, code: int, message: str) -> None:
    _send({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})


def _result(req_id: Any, result: Any) -> None:
    _send({"jsonrpc": "2.0", "id": req_id, "result": result})


# ── 数据读取 ────────────────────────────────────────────────────

_workspace: str = "."


def _temp_path(name: str) -> str:
    return os.path.join(_workspace, "temp", name)


def _read_json(name: str) -> dict | None:
    p = _temp_path(name)
    if not os.path.exists(p):
        return None
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _render_tree(nodes: list[dict]) -> str:
    """把 path 渲染成缩进文本。depth 单调递增，与面板的层级一致。"""
    out: list[str] = []
    depth = 0
    for n in nodes:
        kind = "SYNC  " if n.get("type") == "sync" else "ASYNC "
        space = {"user": "USER", "kernel": "KERN"}.get(n.get("space"), "?   ")
        meta = []
        if n.get("cid") is not None:
            meta.append(f"CID:{n['cid']}")
        if n.get("poll") is not None:
            meta.append(f"Poll:{n['poll']}")
        if n.get("task_ptr"):
            meta.append(f"Task:{n['task_ptr']}")
        if n.get("thread_id") is not None:
            meta.append(f"#{n['thread_id']}")
        head = "  " * depth + f"{kind} {space} {n.get('func', '?')}"
        out.append(head + ("   [" + " | ".join(meta) + "]" if meta else ""))
        depth += 1
    return "\n".join(out)


# ── 工具实现 ────────────────────────────────────────────────────

def tool_get_snapshot(_args: dict) -> str:
    snap = _read_json("ardb_snapshot.json")
    if not snap or not snap.get("path"):
        return ("没有可用的快照。请先在 ARD 调试面板里停下来（任意断点命中），"
                "调试器每次停止都会刷新 temp/ardb_snapshot.json。")

    parts: list[str] = []
    parts.append(f"进程 {snap.get('process_name', '?')} (pid={snap.get('pid', '?')})，"
                 f"所在核 #{snap.get('thread_id', '?')}")
    parts.append("")
    parts.append(_render_tree(snap["path"]))

    ended = snap.get("ended_coros") or []
    if ended:
        parts.append("")
        parts.append(f"已结束的协程 {len(ended)} 个：")
        for e in ended:
            parts.append(f"  - {e.get('func', '?')} (CID:{e.get('cid', '-')})")

    return "\n".join(parts)


def tool_list_tasks(_args: dict) -> str:
    session = _read_json("ardb_session.json")
    if not session or not session.get("snapshots"):
        return ("还没有导出过会话。在调试面板点 Export JSON 之后再来取；"
                "导出文件默认是 temp/ardb_session.json。")

    snaps = session["snapshots"]
    last = snaps[-1]
    lines = [f"会话共 {len(snaps)} 个快照，以下是最新一个（seq={last.get('seq')}）：", ""]
    lines.append("| task_ptr | cid | name | space | pid |")
    lines.append("|---|---|---|---|---|")
    for t in last.get("tasks") or []:
        lines.append("| {} | {} | {} | {} | {} |".format(
            t.get("task_ptr") or "-", t.get("cid", "-"),
            t.get("name") or "-", t.get("space") or "-", t.get("pid", "-")))
    return "\n".join(lines)


def tool_explain_node(args: dict) -> str:
    snap = _read_json("ardb_snapshot.json")
    if not snap or not snap.get("path"):
        return "没有可用的快照。请先在调试器里停下来。"

    want = args.get("cid")
    if want is None:
        return "请提供 cid，例如 {\"cid\": 15}。"

    node = None
    for n in snap["path"]:
        if n.get("cid") == want:
            node = n
            break
    if node is None:
        for e in snap.get("ended_coros") or []:
            if e.get("cid") == want:
                node = e
                node["_ended"] = True
                break
    if node is None:
        return f"当前快照里没有 CID={want} 的节点。"

    lines = [f"CID {want}"]
    lines.append(f"  函数    : {node.get('func', '?')}")
    lines.append(f"  特权级  : {node.get('space', '?')}")
    lines.append(f"  所属进程: pid={node.get('pid', '?')}")
    lines.append(f"  task_ptr: {node.get('task_ptr') or '-'}")
    lines.append(f"  轮询次数: {node.get('poll', '?')}")
    lines.append(f"  状态码  : {node.get('state', '?')}")
    if node.get("thread_id") is not None:
        lines.append(f"  所在核  : #{node['thread_id']}")
    if node.get("_ended"):
        lines.append("  已结束  : 是")
    return "\n".join(lines)


TOOLS = [
    {
        "name": "get_snapshot",
        "description": ("获取调试器当前停止点上构建的异步逻辑调用链。"
                        "返回进程、所在核、完整链路树和已结束协程列表。"
                        "链路里 ASYNC 是协程（经过 poll 断点记录在影子栈里），"
                        "SYNC 是当前协程正在执行的普通函数调用。"),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "list_tasks",
        "description": ("列出最近一次导出会话中的所有协程，"
                        "每项带 task_ptr、cid、name、space（内核/用户）、pid。"),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "explain_node",
        "description": "查看当前快照中指定 cid 的节点详情（函数名、特权级、所属进程、轮询次数等）。",
        "inputSchema": {
            "type": "object",
            "properties": {"cid": {"type": "integer", "description": "协程编号"}},
            "required": ["cid"],
            "additionalProperties": False,
        },
    },
]

DISPATCH = {
    "get_snapshot": tool_get_snapshot,
    "list_tasks": tool_list_tasks,
    "explain_node": tool_explain_node,
}


# ── 消息处理 ────────────────────────────────────────────────────

def handle(msg: dict) -> None:
    method = msg.get("method")
    req_id = msg.get("id")

    # 通知类消息没有 id，不需要回复
    if req_id is None:
        return

    if method == "initialize":
        _result(req_id, {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "ardb-mcp", "version": "0.1.0"},
        })
    elif method == "tools/list":
        _result(req_id, {"tools": TOOLS})
    elif method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name")
        args = params.get("arguments") or {}
        fn = DISPATCH.get(name)
        if fn is None:
            _error(req_id, -32601, f"unknown tool: {name}")
            return
        try:
            text = fn(args)
        except Exception as e:  # 工具内部出错要以 tool result 形式返回，不能断开连接
            text = f"工具执行失败: {e}"
        _result(req_id, {"content": [{"type": "text", "text": text}]})
    elif method in ("resources/list", "prompts/list"):
        # 未声明这些能力，返回空列表让客户端安心
        key = "resources" if method.startswith("resources") else "prompts"
        _result(req_id, {key: []})
    else:
        _error(req_id, -32601, f"method not found: {method}")


def main() -> None:
    global _workspace
    ap = argparse.ArgumentParser(description="ARD async debugger MCP server")
    ap.add_argument("--workspace", default=os.getcwd(),
                    help="包含 temp/ 目录的工作区路径")
    ns = ap.parse_args()
    _workspace = os.path.abspath(ns.workspace)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(msg, list):
            for m in msg:
                handle(m)
        else:
            handle(msg)


if __name__ == "__main__":
    main()
