#!/usr/bin/env bash
# k3-load-and-boot.sh — 加载内核/DTB 并启动
# 前提: k3-jtag-boot.sh 已完成, U-Boot 在 => 提示符, OpenOCD 在跑, picocom 已退出
set -euo pipefail

KERNEL_BIN="${1:-/home/iris/data/async-os_images/k3/coroutine_test.bin}"
DTB="${2:-/home/iris/data/async-os_images/firmware/k3.dtb}"
SERIAL_DEV="${K3_SERIAL_DEV:-/dev/ttyUSB0}"
SERIAL_BAUD="${K3_SERIAL_BAUD:-115200}"

echo "=== 加载内核: $KERNEL_BIN ==="

# 配串口
stty -F "$SERIAL_DEV" "$SERIAL_BAUD" raw -echo 2>/dev/null

# 函数: 往串口发 U-Boot 命令
uboot_cmd() {
    local cmd="$1"
    echo ">>> U-Boot: $cmd"
    # 等 U-Boot 准备好 (查 => 提示符)
    sleep 1
    printf '%s\r\n' "$cmd" > "$SERIAL_DEV"
}

# 函数: 等 fastboot 设备出现, stage 文件, continue
fastboot_stage() {
    local file="$1"
    local desc="$2"

    echo ">>> 等待 fastboot 设备..."
    for ((i=0; i<60; i++)); do
        if sudo fastboot devices 2>/dev/null | grep -q "."; then
            break
        fi
        sleep 0.5
    done

    echo ">>> 发送: $desc ($(du -h "$file" | cut -f1))"
    sudo fastboot stage "$file" 2>&1
    sudo fastboot continue 2>&1
}

# Step 1: 让 U-Boot 进 fastboot 模式加载内核
uboot_cmd "fastboot -l 0x140000000 -s 0x02000000 usb 0"
fastboot_stage "$KERNEL_BIN" "kernel"

# Step 2: 让 U-Boot 进 fastboot 模式加载 DTB
uboot_cmd "fastboot -l 0x138000000 -s 0x00800000 usb 0"
fastboot_stage "$DTB" "dtb"

# Step 3: 启动内核
echo "=== 启动内核 ==="
uboot_cmd "booti 0x140000000 - 0x138000000"

echo ""
echo "=== 内核已启动 ==="
echo "现在在 VS Code (async-os-original 工作区) 选 K3: 内核态协程调试, F5"
echo "调试器会 attach 并 halt CPU (stopAtConnect: true)"

# 恢复串口 (启动 picocom 供后续交互)
echo ""
echo "如需看内核日志: picocom -b 115200 $SERIAL_DEV"