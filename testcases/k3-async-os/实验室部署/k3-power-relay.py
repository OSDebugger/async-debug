#!/usr/bin/env python3
"""
k3-power-relay.py — GSPM1B2 TCP 桥接中继

GSPM1B2 转换器插座在 TCP 模式下作为 Client 主动连接服务器。
本脚本作为 TCP Server 接受插座连接，同时开放本地控制端口，
供 k3-jtag-boot.sh 发送通断电指令。

用法:
    python3 k3-power-relay.py [--device-port 8080] [--control-port 9090]
    或通过环境变量: K3_SOCKET_PORT, K3_CONTROL_PORT

控制协议 (发到 control-port 的 JSON, 一行一条):
    {"key": 1, "messageId": "...", "type": "event"}   # 通电
    {"key": 0, "messageId": "...", "type": "event"}   # 断电
"""

import argparse
import json
import os
import signal
import socket
import sys
import threading
import time

DEVICE_PORT = int(os.environ.get("K3_SOCKET_PORT", "8080"))
CONTROL_PORT = int(os.environ.get("K3_CONTROL_PORT", "9090"))

device_conn: socket.socket | None = None
device_lock = threading.Lock()
running = True


def log(msg: str) -> None:
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def handle_device_connection(conn: socket.socket, addr) -> None:
    """处理插座设备的 TCP 连接，读取设备上报并保持连接。"""
    global device_conn
    with device_lock:
        device_conn = conn
    log(f"插座已连接: {addr}")
    try:
        while running:
            data = conn.recv(4096)
            if not data:
                break
            for line in data.decode("utf-8", errors="replace").splitlines():
                if line.strip():
                    log(f"<== 插座上报: {line.strip()}")
    except (ConnectionResetError, BrokenPipeError, OSError):
        pass
    finally:
        with device_lock:
            if device_conn is conn:
                device_conn = None
        try:
            conn.close()
        except OSError:
            pass
        log("插座已断开")


def send_to_device(payload: str) -> tuple[bool, str]:
    """发送指令到插座设备。返回 (成功, 错误信息)。"""
    with device_lock:
        if device_conn is None:
            return False, "插座未连接"
        try:
            device_conn.sendall((payload.strip() + "\n").encode())
            return True, "OK"
        except OSError as e:
            return False, str(e)


def handle_control_connection(conn: socket.socket, addr) -> None:
    """处理本地控制连接 (来自 boot 脚本)。"""
    try:
        data = conn.recv(4096)
        if not data:
            return
        cmd = data.decode("utf-8", errors="replace").strip()
        log(f"==> 控制指令: {cmd}")

        # 验证 JSON 格式
        try:
            json.loads(cmd)
        except json.JSONDecodeError as e:
            conn.sendall(f"ERROR: JSON 解析失败: {e}\n".encode())
            return

        ok, msg = send_to_device(cmd)
        if ok:
            conn.sendall(b"OK\n")
        else:
            conn.sendall(f"ERROR: {msg}\n".encode())
    except Exception as e:
        try:
            conn.sendall(f"ERROR: {e}\n".encode())
        except OSError:
            pass
    finally:
        try:
            conn.close()
        except OSError:
            pass


def accept_device_loop(server: socket.socket) -> None:
    """持续接受插座连接（处理断开重连）。"""
    while running:
        try:
            conn, addr = server.accept()
            t = threading.Thread(
                target=handle_device_connection, args=(conn, addr), daemon=True
            )
            t.start()
        except (OSError, socket.timeout):
            if running:
                continue


def main() -> None:
    global running

    parser = argparse.ArgumentParser(description="K3 GSPM1B2 TCP 电源桥接中继")
    parser.add_argument("--device-port", type=int, default=DEVICE_PORT, help="插座 TCP 端口")
    parser.add_argument("--control-port", type=int, default=CONTROL_PORT, help="本地控制端口")
    args = parser.parse_args()

    device_port = args.device_port
    control_port = args.control_port

    # 设备监听 socket
    dev_server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    dev_server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    dev_server.bind(("0.0.0.0", device_port))
    dev_server.listen(1)
    dev_server.settimeout(1.0)

    # 控制监听 socket
    ctrl_server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    ctrl_server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    ctrl_server.bind(("127.0.0.1", control_port))
    ctrl_server.listen(5)
    ctrl_server.settimeout(1.0)

    log(f"设备端口: {device_port} (等待插座连接)")
    log(f"控制端口: 127.0.0.1:{control_port} (供 boot 脚本使用)")

    # 优雅退出
    def shutdown(signum, frame):
        global running
        log("收到退出信号，正在关闭...")
        running = False

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    # 设备连接线程
    dev_thread = threading.Thread(
        target=accept_device_loop, args=(dev_server,), daemon=True
    )
    dev_thread.start()

    # 主循环：处理控制连接
    while running:
        try:
            conn, addr = ctrl_server.accept()
            threading.Thread(
                target=handle_control_connection, args=(conn, addr), daemon=True
            ).start()
        except socket.timeout:
            continue
        except OSError:
            if running:
                continue

    dev_server.close()
    ctrl_server.close()
    log("已退出")


if __name__ == "__main__":
    main()