#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MCP server 协议级测试：直接喂 JSON-RPC，检查每个响应。"""
import json
import subprocess
import sys

SERVER = "/home/doris/async-debug-main/scripts/ardb_mcp_server.py"
WS = "/home/doris/async-os"

msgs = [
    {"jsonrpc": "2.0", "id": 1, "method": "initialize",
     "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"}}},
    {"jsonrpc": "2.0", "method": "notifications/initialized"},
    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
     "params": {"name": "get_snapshot", "arguments": {}}},
    {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
     "params": {"name": "list_tasks", "arguments": {}}},
    {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
     "params": {"name": "explain_node", "arguments": {"cid": 15}}},
    {"jsonrpc": "2.0", "id": 6, "method": "tools/call",
     "params": {"name": "nonexistent_tool", "arguments": {}}},
]

# 不需要把每个原始输入都逐行分析；只关心四个关键响应

PROTOCOL_OK = True


def check(cond, label, detail=""):
    global PROTOCOL_OK
    mark = "PASS" if cond else "FAIL"
    if not cond:
        PROTOCOL_OK = False
    print(f"[{mark}] {label}" + (f"  {detail}" if detail and not cond else ""))


def main():
    payload = "\n".join(json.dumps(m, ensure_ascii=False) for m in msgs) + "\n"
    p = subprocess.run(
        [sys.executable, SERVER, "--workspace", WS],
        input=payload, capture_output=True, text=True, timeout=60,
    )

    if p.returncode != 0:
        print("=== stderr ===")
        print(p.stderr[:3000])
        return False

    responses = {}
    for line in p.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        if "id" in r:
            responses[r["id"]] = r

    # 1) initialize
    r1 = responses.get(1)
    if r1 is None:
        print("=== stdout ===")
        print(p.stdout[:2000])
    check(r1 is not None, "initialize 有响应")
    if r1:
        check(r1.get("result", {}).get("serverInfo", {}).get("name") == "ardb-mcp",
              "serverInfo.name 正确", r1)
        check(r1.get("result", {}).get("protocolVersion") == "2024-11-05",
              "protocolVersion 正确")

    # 2) tools/list
    r2 = responses.get(2)
    check(r2 is not None, "tools/list 有响应")
    if r2:
        names = sorted(t["name"] for t in r2.get("result", {}).get("tools", []))
        check(names == ["explain_node", "get_snapshot", "list_tasks"],
              "tools 列表正确", names)
        schemas_ok = all("inputSchema" in t for t in r2["result"]["tools"])
        check(schemas_ok, "每个 tool 都有 inputSchema")

    # 3) get_snapshot
    r3 = responses.get(3)
    check(r3 is not None, "get_snapshot 有响应")
    if r3:
        txt = r3.get("result", {}).get("content", [{}])[0].get("text", "")
        check(len(txt) > 50, "get_snapshot 返回非空文本", len(txt))
        check("ASYNC" in txt or "没有可用的快照" in txt,
              "get_snapshot 内容合理", txt[:100])

    # 4) list_tasks
    r4 = responses.get(4)
    check(r4 is not None, "list_tasks 有响应")
    if r4:
        txt = r4.get("result", {}).get("content", [{}])[0].get("text", "")
        check(len(txt) > 20, "list_tasks 返回非空文本")

    # 5) explain_node
    r5 = responses.get(5)
    check(r5 is not None, "explain_node 有响应")
    if r5:
        txt = r5.get("result", {}).get("content", [{}])[0].get("text", "")
        check("CID 15" in txt or "没有" in txt, "explain_node 定位到节点", txt[:100])

    # 6) 未知工具
    r6 = responses.get(6)
    check(r6 is not None and "error" in r6, "未知工具返回 error 而非崩溃")

    return PROTOCOL_OK


if __name__ == "__main__":
    ok = main()
    print()
    print("=== 结论:", "全部通过" if ok else "有失败项", "===")
    sys.exit(0 if ok else 1)
